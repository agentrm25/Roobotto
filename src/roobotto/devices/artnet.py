"""Passive Art-Net DMX observer on UDP port 6454 (T-06 P1).

Receives ArtDmx packets (OpCode ``0x5000``, little-endian per the Art-Net specification) and
timestamps every change in a universe's DMX payload on the injected clock. Strictly passive:
never transmits any UDP packet.
"""

import hashlib
import socket
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

ARTNET_HEADER = b"Art-Net\x00"
OPCODE_ARTDMX = 0x5000
DEFAULT_PORT = 6454


@dataclass(frozen=True)
class ArtDmxFrame:
    universe: int
    sequence: int
    physical: int
    length: int
    data: bytes


@dataclass(frozen=True)
class ArtNetChange:
    t_ns: int
    universe: int
    sequence: int
    changed_channels: tuple[int, ...]
    """1-based DMX channel indices that changed from the previous frame on this universe."""
    digest: str

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["changed_channels"] = list(self.changed_channels)
        return out


def parse_artdmx(packet: bytes) -> ArtDmxFrame | None:
    """Parse an Art-Net ArtDmx UDP payload, or return ``None`` if invalid or another opcode."""
    if len(packet) < 18 or not packet.startswith(ARTNET_HEADER):
        return None
    opcode = struct.unpack_from("<H", packet, 8)[0]
    if opcode != OPCODE_ARTDMX:
        return None
    prot_ver = struct.unpack_from(">H", packet, 10)[0]
    if prot_ver < 14:
        return None
    sequence, physical, universe = struct.unpack_from("<BBH", packet, 12)
    length = struct.unpack_from(">H", packet, 16)[0]
    if length < 2 or length > 512 or len(packet) < 18 + length:
        return None
    return ArtDmxFrame(
        universe=int(universe),
        sequence=int(sequence),
        physical=int(physical),
        length=int(length),
        data=packet[18 : 18 + length],
    )


class ArtNetObserver:
    """Passive UDP listener that reports changed ArtDmx frames with timestamps."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_PORT,
        *,
        universe: int | None = None,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self.host = host
        self.port = port
        self.universe = universe
        self._clock = clock_ns
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._last: dict[int, bytes] = {}
        self._changes: list[ArtNetChange] = []
        self._subscribers: list[Callable[[ArtNetChange], None]] = []
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.bound_port: int = port

    def subscribe(self, callback: Callable[[ArtNetChange], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def feed(self, packet: bytes, t_ns: int | None = None) -> ArtNetChange | None:
        """Process one raw UDP packet. Safe for both live recv loops and unit tests."""
        frame = parse_artdmx(packet)
        if frame is None:
            return None
        if self.universe is not None and frame.universe != self.universe:
            return None
        ts = self._clock() if t_ns is None else t_ns
        with self._lock:
            prev = self._last.get(frame.universe)
            if prev == frame.data:
                return None
            if prev is None:
                changed = tuple(i + 1 for i, b in enumerate(frame.data) if b != 0)
            else:
                size = max(len(prev), len(frame.data))
                changed = tuple(
                    i + 1
                    for i in range(size)
                    if (prev[i] if i < len(prev) else 0)
                    != (frame.data[i] if i < len(frame.data) else 0)
                )
            self._last[frame.universe] = frame.data
            change = ArtNetChange(
                t_ns=ts,
                universe=frame.universe,
                sequence=frame.sequence,
                changed_channels=changed,
                digest=hashlib.sha256(frame.data).hexdigest()[:12],
            )
            self._changes.append(change)
            self._cond.notify_all()
            subs = list(self._subscribers)
        for cb in subs:
            cb(change)
        return change

    def wait_for_change(
        self, after_ns: int, timeout_s: float, *, universe: int | None = None
    ) -> ArtNetChange | None:
        deadline = time.monotonic() + max(0.0, timeout_s)
        want = self.universe if universe is None else universe
        with self._cond:
            while True:
                for ch in self._changes:
                    if ch.t_ns >= after_ns and (want is None or ch.universe == want):
                        return ch
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)

    def start(self) -> None:
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.settimeout(0.1)
        self._sock = sock
        self.bound_port = int(sock.getsockname()[1])
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        sock = self._sock
        assert sock is not None
        while not self._stop.is_set():
            try:
                data, _ = sock.recvfrom(2048)
            except TimeoutError:
                continue
            except OSError:
                break
            self.feed(data)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        if self._sock is not None:
            self._sock.close()
            self._sock = None
