"""Controllers behind the T-16 workbench tabs (Monitor, Recorder, Run/HUD).

Rules (ADR-018, T-16):
- Every controller wraps the existing CLI/engine functions and holds no decision logic of its own.
- Nothing in the UI imports any MIDI output adapter or reaches an adapter directly.
- Operator actions from the HUD enter strictly through ``Runner.operator`` (``OperatorIn``,
  ADR-011). Arming lives only in ``Engine.armed`` in memory and never persists (I-2).
- HUD subscriptions are read-only observers, so attaching the workbench never changes a replay's
  normalized decision hash (I-19).
"""

import json
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from roobotto.config.loader import load_config
from roobotto.config.ports import Ports
from roobotto.config.rig import Rig
from roobotto.devices import monitor as monitor_mod
from roobotto.engine.clock import SimClock
from roobotto.engine.dry_run import describe_record, walkthrough
from roobotto.engine.inputs import OperatorAction
from roobotto.engine.show import EngineSettings, load_show
from roobotto.engine.spine import Runner, Spine
from roobotto.engine.spine import replay as replay_trace
from roobotto.engine.trace import TraceWriter, load_trace
from roobotto.record import align, capture
from roobotto.record.jsonl import JsonlLog
from roobotto.tracker import follower, propose

SourceFactory = Callable[[capture.SessionConfig], list[capture.AudioSource]]


def _default_sources(config: capture.SessionConfig) -> list[capture.AudioSource]:
    return [
        capture.SoundDeviceSource(
            d.id, d.name, max(d.channels) + 1, config.sample_rate, config.block
        )
        for d in config.devices
    ]


class MonitorController:
    """Wraps ``roobotto.devices.monitor.MidiMonitor`` (listen-only)."""

    def __init__(
        self,
        *,
        rig_path: Path,
        ports_path: Path | None = None,
        opener: monitor_mod.Opener | None = None,
    ) -> None:
        self._rig_path = rig_path
        self._ports_path = ports_path
        self._opener = opener
        self._lock = threading.Lock()
        self._monitor: monitor_mod.MidiMonitor | None = None
        self._last_error: str | None = None
        self._version = 0

    def _load_context(self) -> tuple[Rig | None, dict[str, str] | None]:
        rig: Rig | None = None
        port_map: dict[str, str] | None = None
        if self._rig_path.is_file():
            model, issues = load_config(self._rig_path)
            if not issues and isinstance(model, Rig):
                rig = model
        if self._ports_path and self._ports_path.is_file():
            pmodel, pissues = load_config(self._ports_path)
            if not pissues and isinstance(pmodel, Ports):
                port_map = {k: v for k, v in pmodel.ports.items() if v is not None}
        return rig, port_map

    def start(self, ports: Sequence[str] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._monitor is not None and self._monitor.running:
                return self._status_unlocked()
            chosen = list(ports) if ports else monitor_mod.list_input_ports()
            rig, port_map = self._load_context()
            mon = monitor_mod.MidiMonitor(chosen, rig=rig, port_map=port_map, opener=self._opener)
            mon.start()
            self._monitor = mon
            self._last_error = None
            self._version += 1
            return self._status_unlocked()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if self._monitor is not None:
                self._monitor.stop()
                self._version += 1
            return self._status_unlocked()

    def events_since(self, cursor: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            mon = self._monitor
        if mon is None:
            return []
        return [e.as_dict() for e in mon.events_since(cursor)]

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_unlocked()

    def _status_unlocked(self) -> dict[str, Any]:
        mon = self._monitor
        return {
            "running": bool(mon and mon.running),
            "ports": list(mon.ports) if mon else [],
            "count": mon.count() if mon else 0,
            "error": self._last_error,
            "version": self._version,
        }


class RecorderController:
    """Wraps ``roobotto.record.capture.Session`` and ``roobotto.record.align.validate``."""

    def __init__(self, *, source_factory: SourceFactory | None = None) -> None:
        self._factory = source_factory or _default_sources
        self._lock = threading.Lock()
        self._session: capture.Session | None = None
        self._out_dir: Path | None = None
        self._last_manifest: dict[str, Any] | None = None
        self._last_alignment: dict[str, Any] | None = None
        self._last_overflow_blocks = 0
        self._last_error: str | None = None
        self._version = 0

    def start(self, session_path: Path, out_dir: Path) -> dict[str, Any]:
        with self._lock:
            if self._session is not None:
                raise ValueError("a recording session is already running")
            if (out_dir / "manifest.json").is_file():
                raise ValueError(f"{out_dir} already holds a take; choose another folder")
            config = capture.load_session(session_path)
            raw_sources = self._factory(config)
            session = capture.Session(config, out_dir, raw_sources)
            session.start()
            session.mark_burst("start")
            self._session = session
            self._out_dir = out_dir
            self._last_manifest = None
            self._last_alignment = None
            self._last_overflow_blocks = 0
            self._last_error = None
            self._version += 1
            return self._status_unlocked()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            session = self._session
            if session is None:
                raise ValueError("no recording session is running")
            session.mark_burst("end")
            result = session.stop()
            self._session = None
            self._last_manifest = result.manifest.model_dump(mode="json")
            self._last_overflow_blocks = result.overflow_blocks
            self._version += 1
            return self._status_unlocked()

    def validate(
        self, take_dir: Path, *, reference: str | None = None, tolerance_ms: float = 1.0
    ) -> dict[str, Any]:
        if not (take_dir / "manifest.json").is_file():
            raise ValueError(f"no take at {take_dir}")
        info_path = take_dir / "capture.json"
        device_of: dict[str, str] = {}
        if info_path.is_file():
            info = json.loads(info_path.read_text(encoding="utf-8"))
            for dev in info.get("devices", []):
                for stream in dev.get("channels", {}).values():
                    device_of[str(stream)] = str(dev["id"])
        report = align.validate(
            take_dir, reference=reference, tolerance_ms=tolerance_ms, device_of=device_of
        )
        data = report.as_dict()
        with self._lock:
            self._last_alignment = data
            self._version += 1
        return data

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_unlocked()

    def _status_unlocked(self) -> dict[str, Any]:
        session = self._session
        return {
            "recording": session is not None,
            "out_dir": str(self._out_dir) if self._out_dir else None,
            "devices": [d.model_dump() for d in session.config.devices] if session else [],
            "overflow_blocks": session.overflow_blocks if session else self._last_overflow_blocks,
            "peaks": dict(session.latest_peaks) if session else {},
            "manifest": self._last_manifest,
            "alignment": self._last_alignment,
            "error": self._last_error,
            "version": self._version,
        }


class HudController:
    """Read-only observer and operator-input bridge over ``Spine`` / ``Runner`` (mock only).

    Always starts unarmed with the MIDI adapter disabled. Operator actions go strictly through
    ``Runner.operator`` (``OperatorIn``, ADR-011). Arming is never persisted (I-2).
    """

    def __init__(self, *, config_paths: Sequence[Path]) -> None:
        self._config_paths = list(config_paths)
        self._lock = threading.Lock()
        self._spine: Spine | None = None
        self._runner: Runner | None = None
        self._transcript: list[str] = []
        self._refusals: list[dict[str, Any]] = []
        self._version = 0
        self._source: str = "idle"
        self._clock_ns: int = 0

    def _attach(self, spine: Spine, runner: Runner | None, source: str) -> None:
        self._spine = spine
        self._runner = runner
        self._source = source
        origin = spine.origin_ns or 0
        self._transcript = [
            line for r in spine.records if (line := describe_record(r, origin)) is not None
        ]
        self._refusals = [r for r in spine.records if r.get("type") == "refusal"]
        self._version += 1

    def run_walkthrough(
        self,
        *,
        config_paths: Sequence[Path] | None = None,
        song: str | None = None,
        milestone: int = 1,
        performance: str = "workbench",
    ) -> dict[str, Any]:
        paths = list(config_paths) if config_paths else self._config_paths
        show = load_show(paths, EngineSettings(performance=performance, milestone=milestone))
        chosen = song or (show.setlist.entries[0].song if show.setlist else sorted(show.songs)[0])
        spine = Spine(show)
        clock = SimClock(0)
        runner = Runner(
            spine,
            clock,
            trace=TraceWriter(None, spine.header()),
            log=JsonlLog(None, run_id=performance, config_hash=show.config_hash),
        )
        walkthrough(runner, show, chosen)
        with self._lock:
            self._clock_ns = clock.now_ns()
            self._attach(spine, runner, f"walkthrough:{chosen}")
            return self._state_unlocked()

    def run_trace(
        self,
        trace_path: Path,
        *,
        config_paths: Sequence[Path] | None = None,
        milestone: int = 1,
        performance: str = "workbench",
    ) -> dict[str, Any]:
        paths = list(config_paths) if config_paths else self._config_paths
        show = load_show(paths, EngineSettings(performance=performance, milestone=milestone))
        trace = load_trace(trace_path)
        spine = replay_trace(show, trace)
        with self._lock:
            self._clock_ns = spine.engine.now_ns
            self._attach(spine, None, f"trace:{trace_path.name}")
            return self._state_unlocked()

    def run_take_replay(
        self,
        take_dir: Path,
        *,
        config_paths: Sequence[Path] | None = None,
        reference: Path | None = None,
        milestone: int = 5,
        feeds: Sequence[str] | None = None,
        block: int = 512,
        performance: str = "workbench",
    ) -> dict[str, Any]:
        paths = list(config_paths) if config_paths else self._config_paths
        show = load_show(paths, EngineSettings(performance=performance, milestone=milestone))
        ref_dir = reference if reference is not None else take_dir.parent / "nominal"
        chosen = tuple(feeds) if feeds else follower.DEFAULT_FEEDS
        ref = follower.build_reference([ref_dir], feeds=chosen, block=block)
        result = follower.run_follower(
            take_dir, ref, config=follower.FollowerConfig(feeds=chosen), block=block
        )
        spine = propose.drive(result, show, run_id=performance)
        with self._lock:
            self._clock_ns = spine.engine.now_ns
            self._attach(spine, None, f"replay:{result.annotations.take}")
            return self._state_unlocked()

    def ensure_session(self, *, milestone: int = 1, performance: str = "workbench") -> None:
        with self._lock:
            if self._runner is not None:
                return
            show = load_show(
                self._config_paths, EngineSettings(performance=performance, milestone=milestone)
            )
            spine = Spine(show)
            clock = SimClock(0)
            runner = Runner(
                spine,
                clock,
                trace=TraceWriter(None, spine.header()),
                log=JsonlLog(None, run_id=performance, config_hash=show.config_hash),
            )
            self._clock_ns = 0
            self._attach(spine, runner, "session")

    def operator(self, action: OperatorAction, value: str | None = None) -> dict[str, Any]:
        self.ensure_session()
        with self._lock:
            if self._runner is None:
                raise ValueError(
                    "this replay is read-only; start a walkthrough or live session "
                    "for operator actions"
                )
            self._clock_ns += 1_000_000
            if isinstance(self._runner.clock, SimClock):
                self._runner.clock.jump_to(self._clock_ns)
            records = self._runner.operator(action, value)
            spine = self._spine
            assert spine is not None
            origin = spine.origin_ns or 0
            for r in records:
                line = describe_record(r, origin)
                if line is not None:
                    self._transcript.append(line)
                if r.get("type") == "refusal":
                    self._refusals.append(r)
            self._version += 1
            return self._state_unlocked()

    def state(self) -> dict[str, Any]:
        with self._lock:
            return self._state_unlocked()

    def decision_hash(self) -> str | None:
        with self._lock:
            return self._spine.decision_hash() if self._spine is not None else None

    def _state_unlocked(self) -> dict[str, Any]:
        spine = self._spine
        if spine is None:
            return {
                "source": self._source,
                "song": None,
                "section": None,
                "visit": None,
                "bar": None,
                "beat": None,
                "tempo_bpm": None,
                "mode": "manual",
                "stopped": False,
                "armed": False,
                "tracker_authority": False,
                "preset_b_confirmed": False,
                "awaiting_go": False,
                "hypotheses": [],
                "boundary": None,
                "next_cue": None,
                "refusals": [],
                "transcript": [],
                "sends": 0,
                "decision_hash": None,
                "config_hash": None,
                "version": self._version,
            }
        eng = spine.engine
        tr = eng.tracker.state
        top_h = tr.hypotheses[0] if (tr and tr.hypotheses) else None
        pending = sorted(eng.scheduler.pending(), key=lambda c: c.send_at_ns)
        next_cue = None
        if pending:
            c = pending[0]
            next_cue = {
                "cue_id": c.occurrence.cue_id,
                "section": c.occurrence.section_visit,
                "class": c.cue.cue_class,
                "lifecycle": c.lifecycle,
                "send_at_ns": c.send_at_ns,
            }
        beat_info = tr.beat if tr is not None else None
        return {
            "source": self._source,
            "song": eng.song.id if eng.song else None,
            "section": eng.visit.section if eng.visit else (top_h.section if top_h else None),
            "visit": eng.visit.number if eng.visit else (top_h.visit if top_h else None),
            "bar": top_h.bar if top_h else None,
            "beat": round(beat_info.phase, 2) if beat_info is not None else None,
            "tempo_bpm": (
                round(beat_info.tempo_bpm, 2)
                if beat_info is not None
                else (eng.song.tempo.nominal if eng.song else None)
            ),
            "mode": eng.mode,
            "stopped": eng.stopped,
            "armed": eng.armed,
            "tracker_authority": eng.tracker.authority,
            "preset_b_confirmed": eng.preset_b_confirmed,
            "awaiting_go": eng.awaiting_go,
            "hypotheses": [h.model_dump(mode="json") for h in (tr.hypotheses[:5] if tr else [])],
            "boundary": tr.boundary.model_dump(mode="json") if (tr and tr.boundary) else None,
            "next_cue": next_cue,
            "refusals": list(self._refusals[-20:]),
            "transcript": list(self._transcript[-200:]),
            "sends": sum(1 for r in spine.records if r.get("type") == "output_attempt"),
            "decision_hash": spine.decision_hash(),
            "config_hash": spine.config_hash,
            "version": self._version,
        }
