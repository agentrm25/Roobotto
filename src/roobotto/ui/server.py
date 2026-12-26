"""``roobotto ui``: a standard-library HTTP server for the workbench page (ADR-018).

It binds to 127.0.0.1 only, refuses requests whose Host header is not local (so a page on
another site cannot reach it through DNS rebinding), and does nothing the CLI cannot do: each
endpoint calls the same function as the matching CLI command. Live updates stream over
server-sent events (SSE). Nothing in the UI imports any MIDI output adapter.
"""

import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Literal, cast

from roobotto.devices import doctor as doctor_mod
from roobotto.devices import monitor as monitor_mod
from roobotto.devices import probe
from roobotto.engine.inputs import OperatorAction
from roobotto.ui import worksheet
from roobotto.ui.session_state import (
    HudController,
    MonitorController,
    RecorderController,
    SourceFactory,
)

LOOPBACK = "127.0.0.1"
MAX_BODY = 64 * 1024
_OPERATOR_ACTIONS = frozenset(
    {
        "arm",
        "disarm",
        "resume",
        "confirm_preset_b",
        "enable_tracker",
        "set_mode",
        "select_song",
        "next_song",
        "resync",
    }
)


def page_html() -> str:
    return resources.files("roobotto.ui").joinpath("index.html").read_text(encoding="utf-8")


class Workbench(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        address: tuple[str, int],
        doc: Path,
        rig: Path,
        config_paths: Sequence[Path] = (),
        system: probe.System | None = None,
        cwd: Path | None = None,
        monitor_opener: monitor_mod.Opener | None = None,
        recorder_source_factory: SourceFactory | None = None,
    ) -> None:
        super().__init__(address, Handler)
        self.doc = doc
        self.rig = rig
        self.config_paths = list(config_paths) or [rig]
        self.system = system or probe.live_system()
        self.cwd = cwd or Path.cwd()
        self.closing = threading.Event()
        ports_file = self.cwd / "local" / "ports.yaml"
        self.monitor = MonitorController(
            rig_path=rig,
            ports_path=ports_file if ports_file.is_file() else None,
            opener=monitor_opener,
        )
        self.recorder = RecorderController(source_factory=recorder_source_factory)
        self.hud = HudController(config_paths=self.config_paths)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/"

    def shutdown(self) -> None:
        self.closing.set()
        super().shutdown()

    def server_close(self) -> None:
        self.closing.set()
        self.monitor.stop()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server: Workbench  # pyright: ignore[reportIncompatibleVariableOverride]

    def log_message(self, format: str, *args: Any) -> None:
        return

    # -- helpers --

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        name = host.rsplit(":", 1)[0] if ":" in host else host
        return name in {LOOPBACK, "localhost"}

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, data: Any) -> None:
        self._send(status, json.dumps(data, indent=1).encode("utf-8"), "application/json")

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ValueError("bad request body") from None
        if length < 0 or length > MAX_BODY:
            raise ValueError("bad request body")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return cast(dict[str, Any], data)

    def _refuse_foreign_host(self) -> bool:
        if self._host_ok():
            return False
        self._json(HTTPStatus.FORBIDDEN, {"error": "the workbench answers localhost only"})
        return True

    def _sse(self, snapshot_fn: Callable[[], dict[str, Any]], *, once: bool) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        last_version = -1
        try:
            while not self.server.closing.is_set():
                snap = snapshot_fn()
                ver = int(snap.get("version", 0))
                if ver != last_version or once:
                    last_version = ver
                    payload = f"data: {json.dumps(snap)}\n\n".encode()
                    self.wfile.write(payload)
                    self.wfile.flush()
                if once:
                    break
                self.server.closing.wait(0.25)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _worksheet(self) -> dict[str, Any]:
        return {
            "doc": str(self.server.doc),
            "rig": str(self.server.rig),
            "tests": [asdict(t) for t in worksheet.TESTS],
            "records": worksheet.records(self.server.rig),
            "results": worksheet.logged_results(self.server.doc),
        }

    # -- routes --

    def do_GET(self) -> None:
        if self._refuse_foreign_host():
            return
        path, _, query = self.path.partition("?")
        once = "once=1" in query
        if path == "/":
            self._send(HTTPStatus.OK, page_html().encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/worksheet":
            try:
                self._json(HTTPStatus.OK, self._worksheet())
            except worksheet.WorksheetError as exc:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
        elif path == "/api/devices":
            self._json(HTTPStatus.OK, probe.list_devices(self.server.system).as_dict())
        elif path == "/api/doctor":
            try:
                checks = doctor_mod.run_doctor(
                    self.server.config_paths, self.server.system, self.server.cwd
                )
            except Exception as exc:  # the page shows the error instead of hanging
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"doctor failed: {exc!r}"})
                return
            self._json(
                HTTPStatus.OK,
                {
                    "paths": [str(p) for p in self.server.config_paths],
                    "checks": [c.as_dict() for c in checks],
                    "ready": not doctor_mod.failed(checks),
                },
            )
        elif path == "/api/ports-template":
            try:
                text = probe.ports_template(self.server.rig, probe.list_devices(self.server.system))
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send(HTTPStatus.OK, text.encode("utf-8"), "text/plain; charset=utf-8")
        elif path == "/api/monitor/status":
            self._json(HTTPStatus.OK, self.server.monitor.status())
        elif path == "/api/monitor/events":
            self._sse(
                lambda: {
                    **self.server.monitor.status(),
                    "events": self.server.monitor.events_since(0)[-100:],
                },
                once=once,
            )
        elif path == "/api/record/status":
            self._json(HTTPStatus.OK, self.server.recorder.status())
        elif path == "/api/record/events":
            self._sse(self.server.recorder.status, once=once)
        elif path == "/api/hud/state":
            self._json(HTTPStatus.OK, self.server.hud.state())
        elif path == "/api/hud/events":
            self._sse(self.server.hud.state, once=once)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if self._refuse_foreign_host():
            return
        path = self.path.split("?", 1)[0]
        try:
            data = self._read_json()
        except (ValueError, UnicodeDecodeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/results":
            try:
                result = worksheet.result_from_dict(data)
                written = worksheet.record(result, self.server.doc, self.server.rig)
            except (ValueError, UnicodeDecodeError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._json(HTTPStatus.OK, {"written": [str(p) for p in written]})
        elif path == "/api/monitor/start":
            ports_raw = data.get("ports")
            ports = (
                [str(p) for p in cast(list[Any], ports_raw)]
                if isinstance(ports_raw, list)
                else None
            )
            try:
                self._json(HTTPStatus.OK, self.server.monitor.start(ports))
            except Exception as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        elif path == "/api/monitor/stop":
            self._json(HTTPStatus.OK, self.server.monitor.stop())
        elif path == "/api/record/start":
            session_s = str(data.get("session") or "").strip()
            out_s = str(data.get("out") or "").strip()
            if not session_s or not out_s:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "session and out are required"})
                return
            try:
                self._json(HTTPStatus.OK, self.server.recorder.start(Path(session_s), Path(out_s)))
            except Exception as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        elif path == "/api/record/stop":
            try:
                self._json(HTTPStatus.OK, self.server.recorder.stop())
            except Exception as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        elif path == "/api/record/validate":
            take_s = str(data.get("take") or "").strip()
            if not take_s:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "take is required"})
                return
            ref_raw = data.get("reference")
            tol = float(data.get("tolerance_ms", 1.0))
            try:
                report = self.server.recorder.validate(
                    Path(take_s), reference=str(ref_raw) if ref_raw else None, tolerance_ms=tol
                )
            except Exception as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._json(HTTPStatus.OK, report)
        elif path == "/api/hud/run":
            mode = cast(Literal["walkthrough", "trace", "replay"], data.get("mode", "walkthrough"))
            milestone = int(data.get("milestone", 1))
            try:
                if mode == "walkthrough":
                    song = str(data["song"]) if data.get("song") else None
                    snap = self.server.hud.run_walkthrough(song=song, milestone=milestone)
                elif mode == "trace":
                    trace_s = str(data.get("trace") or "").strip()
                    if not trace_s:
                        raise ValueError("trace path is required")
                    snap = self.server.hud.run_trace(Path(trace_s), milestone=milestone)
                elif mode == "replay":
                    take_s = str(data.get("take") or "").strip()
                    if not take_s:
                        raise ValueError("take folder is required")
                    ref = Path(str(data["reference"])) if data.get("reference") else None
                    feeds_raw = data.get("feeds")
                    feeds = (
                        [str(f) for f in cast(list[Any], feeds_raw)]
                        if isinstance(feeds_raw, list)
                        else None
                    )
                    snap = self.server.hud.run_take_replay(
                        Path(take_s), reference=ref, milestone=milestone, feeds=feeds
                    )
                else:
                    raise ValueError(f"unknown hud run mode '{mode}'")
            except Exception as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._json(HTTPStatus.OK, snap)
        elif path == "/api/hud/operator":
            action_s = str(data.get("action") or "").strip()
            if action_s not in _OPERATOR_ACTIONS:
                self._json(
                    HTTPStatus.BAD_REQUEST, {"error": f"unknown operator action '{action_s}'"}
                )
                return
            value = str(data["value"]) if data.get("value") is not None else None
            try:
                snap = self.server.hud.operator(cast(OperatorAction, action_s), value)
            except Exception as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._json(HTTPStatus.OK, snap)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})


def make_server(
    doc: Path,
    rig: Path,
    port: int = 0,
    host: str = LOOPBACK,
    config_paths: Sequence[Path] = (),
    system: probe.System | None = None,
    cwd: Path | None = None,
    monitor_opener: monitor_mod.Opener | None = None,
    recorder_source_factory: SourceFactory | None = None,
) -> Workbench:
    """Bind the workbench. Any host other than 127.0.0.1 is refused (ADR-018)."""
    if host != LOOPBACK:
        raise ValueError(f"the workbench binds to {LOOPBACK} only, not '{host}'")
    return Workbench(
        (host, port),
        doc=doc,
        rig=rig,
        config_paths=config_paths,
        system=system,
        cwd=cwd,
        monitor_opener=monitor_opener,
        recorder_source_factory=recorder_source_factory,
    )
