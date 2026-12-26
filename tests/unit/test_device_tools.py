"""T-06: tests for midi-monitor (listen-only), passive Art-Net observer, and measure-latency
(strictly bench_verified + I-13 + I-15 + explicit --arm)."""

import json
import socket
import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from roobotto.adapters.midi import MidiBackend
from roobotto.adapters.midi_wire import encode
from roobotto.cli import build_parser, main
from roobotto.config.rig import Rig
from roobotto.devices import artnet, latency, monitor
from roobotto.record.capture import FakeSource


class _FakeMsg:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def bytes(self) -> list[int]:
        return list(self._raw)

    def __str__(self) -> str:
        return f"msg({self._raw.hex()})"


class _FakeInputPort:
    def __init__(self, name: str, callback: Callable[[Any], None]) -> None:
        self.name = name
        self.callback = callback
        self.closed = False

    def emit(self, raw: bytes) -> None:
        self.callback(_FakeMsg(raw))

    def close(self) -> None:
        self.closed = True


class _RecordingBackend(MidiBackend):
    def __init__(self, on_send: Callable[[str, bytes], None] | None = None) -> None:
        self.sent: list[tuple[str, bytes]] = []
        self._on_send = on_send

    def send(self, port: str, data: bytes) -> None:
        self.sent.append((port, data))
        if self._on_send is not None:
            self._on_send(port, data)


def _physical_rig(
    *,
    status: str = "bench_verified",
    bench_log: str | None = "captures/2026-12-25-mvp/m1.md",
    bystander_behavior: str = "ignores",
    profile: str = "physical",
    min_interval_ms: int = 20,
) -> Rig:
    evidence: dict[str, Any] = {}
    if status == "bench_verified" and bench_log is not None:
        evidence["bench_log"] = bench_log
    elif status == "documented":
        evidence["source"] = "E-07"
    values: dict[str, Any] = {
        "chorus": {"kind": "note_on", "data1": 60, "data2": 100} if status != "unknown" else None,
        "verse": {"kind": "note_on", "data1": 62, "data2": 100} if status != "unknown" else None,
    }
    return Rig.model_validate(
        {
            "kind": "rig",
            "schema_version": 0,
            "id": "bench_rig",
            "profile": profile,
            "ports": [
                {"id": "mvp_out", "direction": "out", "transport": "usb"},
                {"id": "helix_usb", "direction": "in", "transport": "usb"},
            ],
            "inputs": [
                {
                    "id": "helix",
                    "paths": [{"port": "helix_usb", "authoritative": True}],
                }
            ],
            "switches": [
                {"id": "sw_go", "port": "helix_usb", "channel": 16, "kind": "cc", "number": 80},
                {"id": "sw_bm", "port": "helix_usb", "channel": 16, "kind": "cc", "number": 81},
                {"id": "sw_stop", "port": "helix_usb", "channel": 16, "kind": "cc", "number": 82},
            ],
            "controls": [
                {"switch": "sw_go", "gesture": "press", "action": "go"},
                {"switch": "sw_bm", "gesture": "tap", "action": "back"},
                {"switch": "sw_bm", "gesture": "hold", "action": "manual"},
                {"switch": "sw_stop", "gesture": "press", "action": "stop"},
            ],
            "devices": [
                {
                    "id": "mvp",
                    "kind": "lighting",
                    "owner": "roobotto",
                    "receives": [{"port": "mvp_out", "channel": 3, "behavior": "intended"}],
                    "commands": {
                        "scene": {
                            "type": "one_shot",
                            "port": "mvp_out",
                            "channel": 3,
                            "values": values,
                            "status": status,
                            "evidence": evidence,
                            "min_interval_ms": min_interval_ms,
                        }
                    },
                },
                {
                    "id": "helix",
                    "kind": "guitar",
                    "owner": "performer",
                    "receives": [{"port": "mvp_out", "channel": 3, "behavior": bystander_behavior}],
                },
            ],
        }
    )


def _artdmx_packet(universe: int, sequence: int, data: bytes) -> bytes:
    header = b"Art-Net\x00" + struct.pack("<H", 0x5000) + struct.pack(">H", 14)
    body = struct.pack("<BBH", sequence, 0, universe) + struct.pack(">H", len(data)) + data
    return header + body


# --- midi-monitor ---


def test_midi_monitor_decodes_logs_and_resolves_paths(tmp_path: Path) -> None:
    opened: dict[str, _FakeInputPort] = {}

    def fake_opener(name: str, cb: Callable[[Any], None]) -> _FakeInputPort:
        port = _FakeInputPort(name, cb)
        opened[name] = port
        return port

    rig = _physical_rig()
    clock_val = [1_000_000]
    seen: list[monitor.MonitorEvent] = []
    log_path = tmp_path / "midi.jsonl"

    mon = monitor.MidiMonitor(
        ["Helix USB", "KeyLab"],
        rig=rig,
        port_map={"helix_usb": "Helix USB"},
        opener=fake_opener,
        clock_ns=lambda: clock_val[0],
        log_path=log_path,
    )
    mon.subscribe(seen.append)
    mon.start()
    try:
        assert set(opened) == {"Helix USB", "KeyLab"}
        # Channel 1 CC69=2 on authoritative helix_usb path.
        opened["Helix USB"].emit(encode("control_change", 1, 69, 2))
        clock_val[0] = 2_000_000
        # Non-channel system message (clock 0xF8).
        opened["KeyLab"].emit(bytes([0xF8]))
    finally:
        mon.stop()

    assert all(p.closed for p in opened.values())
    assert len(seen) == 2
    ev0, ev1 = seen
    assert ev0.rig_port == "helix_usb"
    assert ev0.path == "helix (authoritative)"
    assert ev0.kind == "control_change"
    assert ev0.channel == 1
    assert ev0.data1 == 69 and ev0.data2 == 2
    assert ev1.rig_port is None
    assert ev1.kind == "other" and ev1.channel is None

    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[0]["channel"] == 1


# --- Art-Net observer ---


def test_parse_artdmx_valid_and_invalid() -> None:
    pkt = _artdmx_packet(universe=1, sequence=7, data=bytes([10, 20, 30, 40]))
    frame = artnet.parse_artdmx(pkt)
    assert frame is not None
    assert frame.universe == 1
    assert frame.sequence == 7
    assert frame.length == 4
    assert frame.data == bytes([10, 20, 30, 40])

    # Wrong signature
    assert artnet.parse_artdmx(b"NotArt!\x00" + pkt[8:]) is None
    # Different opcode (ArtPoll 0x2000)
    poll = b"Art-Net\x00" + struct.pack("<H", 0x2000) + struct.pack(">H", 14) + b"\x00" * 6
    assert artnet.parse_artdmx(poll) is None
    # Too short
    assert artnet.parse_artdmx(b"Art-Net\x00") is None


def test_artnet_observer_loopback_detects_changes_only() -> None:
    obs = artnet.ArtNetObserver(host="127.0.0.1", port=0, universe=0)
    changes: list[artnet.ArtNetChange] = []
    obs.subscribe(changes.append)
    obs.start()
    try:
        port = obs.bound_port
        assert port > 0
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            p1 = _artdmx_packet(0, 1, bytes([0, 255, 0, 0]))
            p2_same = _artdmx_packet(0, 2, bytes([0, 255, 0, 0]))
            p3_diff = _artdmx_packet(0, 3, bytes([0, 128, 64, 0]))
            p4_other_u = _artdmx_packet(2, 4, bytes([1, 2, 3, 4]))
            sock.sendto(p1, ("127.0.0.1", port))
            time.sleep(0.05)
            sock.sendto(p2_same, ("127.0.0.1", port))
            time.sleep(0.05)
            sock.sendto(p4_other_u, ("127.0.0.1", port))
            time.sleep(0.05)
            sock.sendto(p3_diff, ("127.0.0.1", port))
            time.sleep(0.1)
        finally:
            sock.close()
    finally:
        obs.stop()

    assert len(changes) == 2
    assert changes[0].universe == 0
    assert changes[1].changed_channels == (2, 3)


# --- measure-latency ---


def test_measure_latency_refuses_unsafe_targets() -> None:
    det = latency.FakeDetector([])
    backend = _RecordingBackend()

    # Unknown command refused even in mock mode (I-1).
    unknown_rig = _physical_rig(status="bench_verified")
    unknown_dev = unknown_rig.devices[0].model_copy(
        update={
            "commands": {
                "scene": unknown_rig.devices[0]
                .commands["scene"]
                .model_copy(update={"status": "unknown"})
            }
        }
    )
    unknown_rig = unknown_rig.model_copy(update={"devices": [unknown_dev, unknown_rig.devices[1]]})
    with pytest.raises(latency.LatencyError, match="bench_verified"):
        latency.measure_latency(
            unknown_rig,
            "mvp.scene",
            "chorus",
            count=3,
            interval_ms=30,
            backend=backend,
            detector=det,
            reference_method="fake",
            calibration_error_ms=0.1,
            mock=True,
        )

    # Documented (not bench_verified) refused.
    doc_rig = _physical_rig(status="bench_verified")
    doc_dev = doc_rig.devices[0].model_copy(
        update={
            "commands": {
                "scene": doc_rig.devices[0]
                .commands["scene"]
                .model_copy(update={"status": "documented"})
            }
        }
    )
    doc_rig = doc_rig.model_copy(update={"devices": [doc_dev, doc_rig.devices[1]]})
    with pytest.raises(latency.LatencyError, match="bench_verified"):
        latency.measure_latency(
            doc_rig,
            "mvp.scene",
            "chorus",
            count=3,
            interval_ms=30,
            backend=backend,
            detector=det,
            reference_method="fake",
            calibration_error_ms=0.1,
            armed=True,
        )

    # I-13 recipient collision refused (bypass validator via model_construct).
    bad_rig = _physical_rig(bystander_behavior="ignores")
    bad_helix = bad_rig.devices[1].model_copy(
        update={
            "receives": [bad_rig.devices[1].receives[0].model_copy(update={"behavior": "unknown"})]
        }
    )
    colliding = bad_rig.model_copy(update={"devices": [bad_rig.devices[0], bad_helix]})
    with pytest.raises(latency.LatencyError, match="I-13"):
        latency.validate_latency_target(colliding, "mvp.scene", "chorus", interval_ms=30)

    # I-15 rate limit violation refused.
    with pytest.raises(latency.LatencyError, match="min_interval_ms"):
        latency.validate_latency_target(
            _physical_rig(min_interval_ms=50), "mvp.scene", "chorus", interval_ms=20
        )

    # Unarmed physical send refused (I-2).
    with pytest.raises(latency.LatencyError, match="not armed"):
        latency.measure_latency(
            _physical_rig(),
            "mvp.scene",
            "chorus",
            count=3,
            interval_ms=30,
            backend=backend,
            detector=det,
            reference_method="fake",
            calibration_error_ms=0.1,
            armed=False,
        )
    assert backend.sent == []


def test_measure_latency_computes_distribution_with_fake_detector() -> None:
    rig = _physical_rig()
    now_ns = [1_000_000_000]
    delays_ms = [10.0, 12.0, 14.0, 16.0, 18.0]
    det = latency.FakeDetector([d for d in delays_ms])
    backend = _RecordingBackend()

    report = latency.measure_latency(
        rig,
        "mvp.scene",
        "chorus",
        count=5,
        interval_ms=30,
        backend=backend,
        detector=det,
        reference_method="light_sensor",
        calibration_error_ms=0.5,
        fixture_response_ms=25.0,
        armed=True,
        clock_ns=lambda: now_ns[0],
        sleep=lambda s: None,
    )
    assert len(backend.sent) == 5
    # Encoded with midi_wire on channel 3 (status 0x92).
    assert backend.sent[0] == ("mvp_out", encode("note_on", 3, 60, 100))
    assert report.count_requested == 5
    assert report.count_detected == 5
    assert report.count_missed == 0
    assert report.median_ms == pytest.approx(14.0)
    assert report.min_ms == pytest.approx(10.0)
    assert report.max_ms == pytest.approx(18.0)
    assert report.reference_method == "light_sensor"
    assert report.calibration_error_ms == 0.5
    assert report.fixture_response_ms == 25.0
    assert "median 14" in "\n".join(report.render())


def test_measure_latency_with_loopback_artnet_detector() -> None:
    rig = _physical_rig()
    obs = artnet.ArtNetObserver(host="127.0.0.1", port=0, universe=0)
    obs.start()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    seq = [1]

    def on_send(port: str, data: bytes) -> None:
        val = 255 if seq[0] % 2 else 0
        pkt = _artdmx_packet(0, seq[0], bytes([val, 0]))
        seq[0] += 1
        sock.sendto(pkt, ("127.0.0.1", obs.bound_port))

    try:
        report = latency.measure_latency(
            rig,
            "mvp.scene",
            "chorus",
            count=3,
            interval_ms=25,
            backend=_RecordingBackend(on_send=on_send),
            detector=latency.ArtNetDetector(obs, universe=0),
            reference_method="artnet_udp",
            calibration_error_ms=0.2,
            armed=True,
            timeout_ms=500.0,
        )
    finally:
        sock.close()
        obs.stop()

    assert report.count_detected == 3
    assert report.median_ms is not None and report.median_ms >= 0.0


def test_audio_level_detector_uses_fake_source() -> None:
    import numpy as np

    rate = 48_000
    block = 256

    def signal(first: int, frames: int) -> Any:
        out = np.zeros((frames, 1), dtype=np.float64)
        # Pulse at sample 512.
        if first <= 512 < first + frames:
            out[512 - first, 0] = 0.9
        return out

    src = FakeSource("sensor", 1, rate, block, blocks=6, signal=signal, pace_s=0.002)
    det = latency.AudioLevelDetector(src, channel=0, sample_rate=rate, threshold=0.5)
    det.start()
    try:
        t0 = time.monotonic_ns()
        hit = det.wait_for_event(t0, timeout_s=1.0)
    finally:
        det.stop()
    assert hit is not None and hit >= t0


def test_cli_device_tool_parsers_and_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = build_parser()
    assert p.parse_args(["midi-monitor", "--duration", "1"]).func.__name__ == "_midi_monitor"
    assert p.parse_args(["artnet-observe", "--port", "6454"]).func.__name__ == "_artnet_observe"
    assert (
        p.parse_args(
            [
                "measure-latency",
                "--rig",
                "r.yaml",
                "--command",
                "mvp.scene",
                "--value",
                "chorus",
                "--reference",
                "artnet",
                "--calibration-error-ms",
                "0.5",
            ]
        ).func.__name__
        == "_measure_latency"
    )

    # Running measure-latency on the template rig (unknown status) fails with exit 1.
    rc = main(
        [
            "measure-latency",
            "--rig",
            str(Path(__file__).parents[2] / "examples" / "rig.template.yaml"),
            "--command",
            "mvp.scene",
            "--value",
            "chorus",
            "--mock",
            "--count",
            "2",
            "--reference",
            "mock",
            "--calibration-error-ms",
            "0.0",
        ]
    )
    assert rc == 1
    assert "bench_verified" in capsys.readouterr().err
