"""``roobotto midi-monitor`` (T-06): listen-only MIDI input monitor.

Opens ONLY input ports (never outputs). Channel messages are decoded strictly through
``roobotto.adapters.midi_wire.decode`` (I-10: no channel arithmetic outside ``midi_wire``).
Supports subscriber callbacks and a bounded history so both the CLI and the workbench SSE
stream share one implementation.
"""

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from roobotto.adapters.midi_wire import decode
from roobotto.config.rig import Rig
from roobotto.engine.show import canonical_json
from roobotto.record.capture import midi_input_names, open_mido_input

Opener = Callable[[str, Callable[[Any], None]], Any]


@dataclass(frozen=True)
class MonitorEvent:
    seq: int
    t_ns: int
    port: str
    rig_port: str | None
    path: str
    kind: str
    channel: int | None
    data1: int | None
    data2: int | None
    raw_bytes: list[int]
    message: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def list_input_ports() -> list[str]:
    return midi_input_names()


class MidiMonitor:
    """Thread-safe, listen-only monitor over one or more MIDI input ports."""

    def __init__(
        self,
        ports: Sequence[str],
        *,
        rig: Rig | None = None,
        port_map: Mapping[str, str] | None = None,
        opener: Opener | None = None,
        clock_ns: Callable[[], int] = time.monotonic_ns,
        log_path: Path | None = None,
        max_history: int = 500,
    ) -> None:
        self.ports = list(ports)
        self._opener = opener or open_mido_input
        self._clock = clock_ns
        self._log_path = log_path
        self._lock = threading.Lock()
        self._history: deque[MonitorEvent] = deque(maxlen=max_history)
        self._subscribers: list[Callable[[MonitorEvent], None]] = []
        self._open: list[Any] = []
        self._handle: Any = None
        self._seq = 0
        self.running = False
        self._rig_port_by_os: dict[str, str] = {}
        self._path_by_rig_port: dict[str, str] = {}
        if port_map:
            for rig_id, os_name in port_map.items():
                self._rig_port_by_os[os_name] = rig_id
        if rig is not None:
            for src in rig.inputs:
                for p in src.paths:
                    label = "authoritative" if p.authoritative else "non-authoritative"
                    self._path_by_rig_port[p.port] = f"{src.id} ({label})"

    def subscribe(self, callback: Callable[[MonitorEvent], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def start(self) -> None:
        if self.running:
            return
        if self._log_path is not None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self._log_path.open("a", encoding="utf-8")
        try:
            for port in self.ports:
                self._open.append(self._opener(port, self._make_callback(port)))
        except Exception:
            self.stop()
            raise
        self.running = True

    def stop(self) -> None:
        for port in self._open:
            close = getattr(port, "close", None)
            if close is not None:
                close()
        self._open.clear()
        if self._handle is not None:
            self._handle.close()
            self._handle = None
        self.running = False

    def events_since(self, cursor: int = 0) -> list[MonitorEvent]:
        with self._lock:
            return [e for e in self._history if e.seq > cursor]

    def count(self) -> int:
        with self._lock:
            return self._seq

    def _make_callback(self, port: str) -> Callable[[Any], None]:
        def on_message(msg: Any) -> None:
            t_ns = self._clock()
            raw = list(msg.bytes()) if hasattr(msg, "bytes") else []
            kind = "other"
            channel: int | None = None
            data1: int | None = None
            data2: int | None = None
            if raw:
                try:
                    kind, channel, data1, data2 = decode(bytes(raw))
                except ValueError:
                    kind = "other"
            rig_port = self._rig_port_by_os.get(port)
            path = self._path_by_rig_port.get(rig_port, port) if rig_port else port
            with self._lock:
                self._seq += 1
                event = MonitorEvent(
                    seq=self._seq,
                    t_ns=t_ns,
                    port=port,
                    rig_port=rig_port,
                    path=path,
                    kind=kind,
                    channel=channel,
                    data1=data1,
                    data2=data2,
                    raw_bytes=raw,
                    message=str(msg),
                )
                self._history.append(event)
                if self._handle is not None:
                    self._handle.write(canonical_json(event.as_dict()) + "\n")
                    self._handle.flush()
                subs = list(self._subscribers)
            for cb in subs:
                cb(event)

        return on_message


def format_event(event: MonitorEvent, origin_ns: int = 0) -> str:
    rel_s = (event.t_ns - origin_ns) / 1_000_000_000.0
    if event.channel is not None:
        detail = f"{event.kind} ch={event.channel} d1={event.data1}" + (
            f" d2={event.data2}" if event.data2 is not None else ""
        )
    else:
        detail = event.message
    return f"{rel_s:10.4f} s  [{event.path}]  {detail}"
