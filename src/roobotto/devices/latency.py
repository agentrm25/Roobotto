"""``roobotto measure-latency`` (T-06): repeatable latency measurement for ``bench_verified``
commands only.

Safety contract (AGENTS.md rules 1-2, ADR-009, I-1, I-2, I-10, I-13, I-15):
- Every command is checked by ``validate_latency_target`` before any send, even in ``--mock`` mode:
  it must exist on a Roobotto-owned device, be marked ``bench_verified`` with a valid ``captures/``
  bench log, have a concrete wire message, pass the I-13 recipient check, and respect
  ``min_interval_ms``.
- Physical sends additionally require ``rig.profile == "physical"``, explicit ``armed=True``
  (CLI ``--arm``), and a constructed ``MidiBackend``.
- Wire encoding goes exclusively through ``roobotto.adapters.midi_wire.encode`` (I-10).
"""

import hashlib
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

import numpy as np

from roobotto.adapters.midi import MidiAdapter, MidiBackend
from roobotto.adapters.midi_wire import encode
from roobotto.adapters.mock import MockAdapter
from roobotto.config.rig import Command, DeviceCapability, Rig, WireMessage
from roobotto.devices.artnet import ArtNetObserver
from roobotto.record.capture import AudioSource, Block, Callback

NS_PER_MS = 1_000_000


class LatencyError(ValueError):
    pass


class LatencyDetector(Protocol):
    def wait_for_event(self, send_ns: int, timeout_s: float) -> int | None: ...


@dataclass(frozen=True)
class LatencyReport:
    command: str
    value: str
    bench_log: str
    reference_method: str
    calibration_error_ms: float
    fixture_response_ms: float | None
    count_requested: int
    count_detected: int
    count_missed: int
    min_ms: float | None
    median_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    max_ms: float | None
    samples_ms: list[float]
    config_hash: str
    mock: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def render(self) -> list[str]:
        mode = "mock" if self.mock else "physical"
        lines = [
            f"measure-latency [{mode}] {self.command}={self.value} (bench_log: {self.bench_log})",
            f"reference: {self.reference_method} "
            f"(calibration error {self.calibration_error_ms:g} ms)",
        ]
        if self.fixture_response_ms is not None:
            lines.append(f"fixture response (counted separately): {self.fixture_response_ms:g} ms")
        lines.append(
            f"detected {self.count_detected}/{self.count_requested} (missed {self.count_missed})"
        )
        if self.median_ms is not None:
            lines.append(
                f"min {self.min_ms:.3f} ms · median {self.median_ms:.3f} ms · "
                f"p95 {self.p95_ms:.3f} ms · p99 {self.p99_ms:.3f} ms · max {self.max_ms:.3f} ms"
            )
        lines.append(f"config hash {self.config_hash[:12]}")
        return lines


class FakeDetector:
    """Deterministic detector for tests: returns ``send_ns + delay_ms`` for each call."""

    def __init__(self, delays_ms: list[float | None]) -> None:
        self._delays = list(delays_ms)
        self._idx = 0

    def wait_for_event(self, send_ns: int, timeout_s: float) -> int | None:
        if self._idx >= len(self._delays):
            return None
        d = self._delays[self._idx]
        self._idx += 1
        return None if d is None else send_ns + round(d * NS_PER_MS)


class ArtNetDetector:
    """Detects latency from a passive ``ArtNetObserver`` on the same Mac clock."""

    def __init__(self, observer: ArtNetObserver, *, universe: int | None = None) -> None:
        self._observer = observer
        self._universe = universe

    def wait_for_event(self, send_ns: int, timeout_s: float) -> int | None:
        change = self._observer.wait_for_change(send_ns, timeout_s, universe=self._universe)
        return None if change is None else change.t_ns


class AudioLevelDetector:
    """Detects a threshold crossing on an audio input channel (e.g. light sensor).

    Uses ``roobotto.record.capture.Callback`` so the audio callback only timestamps, copies and
    appends to a deque (AGENTS.md rule 8).
    """

    def __init__(
        self,
        source: AudioSource,
        *,
        channel: int,
        sample_rate: int,
        threshold: float = 0.25,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self.source = source
        self.channel = channel
        self.sample_rate = sample_rate
        self.threshold = threshold
        self._clock = clock_ns
        self._queue: deque[Block] = deque()
        self._callback = Callback(source.device, self._queue)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._hits_ns: list[int] = []
        self._t0_adc: float | None = None
        self._t0_ns: int | None = None

    def start(self) -> None:
        self._stop.clear()
        self.source.start(self._callback)
        self._thread = threading.Thread(target=self._drain_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.source.stop()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _drain_loop(self) -> None:
        while not self._stop.is_set():
            if not self._queue:
                time.sleep(0.001)
                continue
            while self._queue:
                block = self._queue.popleft()
                if self._t0_adc is None:
                    self._t0_adc = block.adc_time
                    self._t0_ns = self._clock()
                col = block.samples[:, self.channel] if block.samples.ndim == 2 else block.samples
                hits = np.flatnonzero(np.abs(col) >= self.threshold)
                if len(hits):
                    offset_s = (block.adc_time - self._t0_adc) + int(hits[0]) / self.sample_rate
                    hit_ns = (self._t0_ns or self._clock()) + round(offset_s * 1_000_000_000)
                    with self._cond:
                        self._hits_ns.append(hit_ns)
                        self._cond.notify_all()

    def wait_for_event(self, send_ns: int, timeout_s: float) -> int | None:
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._cond:
            while True:
                for ts in self._hits_ns:
                    if ts >= send_ns:
                        return ts
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)


def validate_latency_target(
    rig: Rig, command_ref: str, value: str, *, interval_ms: float
) -> tuple[DeviceCapability, Command, WireMessage]:
    """Enforce I-1, ownership, I-13 and I-15 before any latency measurement."""
    device_id, sep, cmd_name = command_ref.partition(".")
    if not sep or not device_id or not cmd_name:
        raise LatencyError(f"command '{command_ref}' must be <device>.<command>")
    device = rig.device(device_id)
    if device is None:
        raise LatencyError(f"device '{device_id}' is not in rig '{rig.id}'")
    if device.owner != "roobotto":
        raise LatencyError(f"device '{device_id}' is owned by '{device.owner}', not roobotto")
    command = device.commands.get(cmd_name)
    if command is None:
        raise LatencyError(f"device '{device_id}' has no command '{cmd_name}'")
    if command.status != "bench_verified" or command.evidence.bench_log is None:
        raise LatencyError(
            f"command '{command_ref}' is '{command.status}': measure-latency requires "
            "bench_verified with a bench_log under captures/ (I-1, no override)"
        )
    if value not in command.values or command.values[value] is None:
        raise LatencyError(f"value '{value}' has no verified wire message on '{command_ref}'")
    wire = command.values[value]
    assert wire is not None
    if interval_ms < command.min_interval_ms:
        raise LatencyError(
            f"interval_ms ({interval_ms}) is below min_interval_ms "
            f"({command.min_interval_ms}) for '{command_ref}' (I-15)"
        )
    listeners: dict[tuple[str, int], list[tuple[str, str]]] = defaultdict(list)
    for dev in rig.devices:
        for listen in dev.receives:
            listeners[(listen.port, listen.channel)].append((dev.id, listen.behavior))
    group = listeners[(command.port, command.channel)]
    if (device.id, "intended") not in group:
        raise LatencyError(
            f"'{device.id}' does not list {command.port} ch {command.channel} as intended (I-13)"
        )
    for other, behavior in group:
        wanted = "intended" if other == device.id else "ignores"
        if behavior != wanted:
            raise LatencyError(
                f"recipient '{other}' on {command.port} ch {command.channel} is '{behavior}', "
                f"not '{wanted}' (I-13)"
            )
    return device, command, wire


def measure_latency(
    rig: Rig,
    command_ref: str,
    value: str,
    *,
    count: int,
    interval_ms: float,
    backend: MidiBackend | None,
    detector: LatencyDetector,
    reference_method: str,
    calibration_error_ms: float,
    fixture_response_ms: float | None = None,
    armed: bool = False,
    mock: bool = False,
    alternate_value: str | None = None,
    timeout_ms: float = 500.0,
    clock_ns: Callable[[], int] = time.monotonic_ns,
    sleep: Callable[[float], None] = time.sleep,
) -> LatencyReport:
    if count <= 0:
        raise LatencyError("count must be positive")
    _, command, wire = validate_latency_target(rig, command_ref, value, interval_ms=interval_ms)
    alt_wire: WireMessage | None = None
    if alternate_value is not None:
        _, _, alt_wire = validate_latency_target(
            rig, command_ref, alternate_value, interval_ms=interval_ms
        )

    if mock:
        adapter: MockAdapter | MidiAdapter = MockAdapter()
    else:
        if rig.profile != "physical":
            raise LatencyError(
                f"rig '{rig.id}' is in '{rig.profile}' profile; physical send refused (I-1)"
            )
        if not armed:
            raise LatencyError("outputs are not armed; pass --arm to send to hardware (I-2)")
        if backend is None:
            raise LatencyError("no MIDI backend configured for physical send")
        adapter = MidiAdapter(backend)

    primary_bytes = encode(wire.kind, command.channel, wire.data1, wire.data2)
    alt_bytes = (
        encode(alt_wire.kind, command.channel, alt_wire.data1, alt_wire.data2)
        if alt_wire is not None
        else None
    )
    samples_ms: list[float] = []
    missed = 0
    for i in range(count):
        if alt_bytes is not None:
            adapter.send(command.port, alt_bytes, f"{command_ref}={alternate_value}")
            sleep(interval_ms / 1000.0)
        send_ns = clock_ns()
        res = adapter.send(command.port, primary_bytes, f"{command_ref}={value}#{i}")
        if res == "failed":
            missed += 1
            continue
        hit_ns = detector.wait_for_event(send_ns, timeout_ms / 1000.0)
        if hit_ns is None or hit_ns < send_ns:
            missed += 1
        else:
            samples_ms.append((hit_ns - send_ns) / NS_PER_MS)
        if i + 1 < count:
            sleep(interval_ms / 1000.0)

    config_hash = hashlib.sha256(rig.model_dump_json().encode("utf-8")).hexdigest()
    bench_log = command.evidence.bench_log or ""
    if samples_ms:
        arr = np.asarray(samples_ms, dtype=np.float64)
        return LatencyReport(
            command=command_ref,
            value=value,
            bench_log=bench_log,
            reference_method=reference_method,
            calibration_error_ms=calibration_error_ms,
            fixture_response_ms=fixture_response_ms,
            count_requested=count,
            count_detected=len(samples_ms),
            count_missed=missed,
            min_ms=round(float(np.min(arr)), 4),
            median_ms=round(float(np.median(arr)), 4),
            p95_ms=round(float(np.percentile(arr, 95)), 4),
            p99_ms=round(float(np.percentile(arr, 99)), 4),
            max_ms=round(float(np.max(arr)), 4),
            samples_ms=[round(x, 4) for x in samples_ms],
            config_hash=config_hash,
            mock=mock,
        )
    return LatencyReport(
        command=command_ref,
        value=value,
        bench_log=bench_log,
        reference_method=reference_method,
        calibration_error_ms=calibration_error_ms,
        fixture_response_ms=fixture_response_ms,
        count_requested=count,
        count_detected=0,
        count_missed=missed,
        min_ms=None,
        median_ms=None,
        p95_ms=None,
        p99_ms=None,
        max_ms=None,
        samples_ms=[],
        config_hash=config_hash,
        mock=mock,
    )
