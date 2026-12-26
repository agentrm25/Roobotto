"""I-19: attaching the workbench HUD never changes a replay's normalized decision hash (T-16)."""

import json
import shutil
import threading
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

from roobotto.engine.dry_run import dry_run
from roobotto.engine.show import EngineSettings, load_show
from roobotto.engine.spine import replay
from roobotto.engine.trace import load_trace
from roobotto.eval import synth
from roobotto.ui.server import make_server

ROOT = Path(__file__).parents[2]
DOC = ROOT / "docs" / "hardware-verification.md"
RIG = ROOT / "examples" / "rig.template.yaml"
ANTHEM = ROOT / "examples" / "songs" / "synthetic_anthem.yaml"


def _get(port: int, path: str) -> Any:
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    assert resp.status == 200
    return raw


def _post(port: int, path: str, body: dict[str, Any]) -> dict[str, Any]:
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    data = json.dumps(body).encode()
    conn.request(
        "POST",
        path,
        body=data,
        headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    assert resp.status == 200, raw.decode()
    out: dict[str, Any] = json.loads(raw)
    return out


def test_hud_walkthrough_and_take_replay_match_cli_decision_hash(tmp_path: Path) -> None:
    doc, rig = tmp_path / "hv.md", tmp_path / "rig.yaml"
    shutil.copy(DOC, doc)
    shutil.copy(RIG, rig)

    corpus = tmp_path / "corpus"
    folders = synth.render_song_file(ANTHEM, corpus, ["nominal"], sample_rate=8_000)
    take_dir = folders[0]

    cli_walk = dry_run([ROOT / "examples"], song="synthetic_anthem", performance="workbench")
    cli_walk_hash = cli_walk[-1].split()[-1]

    cli_replay = dry_run(
        [ROOT / "examples"],
        replay_take=take_dir,
        reference=take_dir,
        milestone=5,
        performance="workbench",
    )
    cli_replay_hash = cli_replay[-1].split()[-1]

    srv = make_server(doc=doc, rig=rig, port=0, config_paths=[ROOT / "examples"], cwd=tmp_path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        walk_state = _post(
            port,
            "/api/hud/run",
            {"mode": "walkthrough", "song": "synthetic_anthem", "milestone": 1},
        )
        assert walk_state["decision_hash"] == cli_walk_hash
        sse_raw = _get(port, "/api/hud/events?once=1")
        assert b"data:" in sse_raw

        replay_state = _post(
            port,
            "/api/hud/run",
            {
                "mode": "replay",
                "take": str(take_dir),
                "reference": str(take_dir),
                "milestone": 5,
            },
        )
        assert replay_state["decision_hash"] == cli_replay_hash
        assert replay_state["sends"] >= 1
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_hud_trace_replay_matches_direct_replay_hash(tmp_path: Path) -> None:
    doc, rig = tmp_path / "hv.md", tmp_path / "rig.yaml"
    shutil.copy(DOC, doc)
    shutil.copy(RIG, rig)

    show = load_show([ROOT / "examples"], EngineSettings(performance="workbench", milestone=1))
    from roobotto.engine.clock import SimClock
    from roobotto.engine.dry_run import walkthrough
    from roobotto.engine.spine import Runner, Spine
    from roobotto.engine.trace import TraceWriter
    from roobotto.record.jsonl import JsonlLog

    trace_path = tmp_path / "trace.jsonl"
    spine = Spine(show)
    writer = TraceWriter(trace_path, spine.header())
    runner = Runner(
        spine,
        SimClock(0),
        trace=writer,
        log=JsonlLog(None, run_id="workbench", config_hash=show.config_hash),
    )
    walkthrough(runner, show, "synthetic_anthem")
    writer.close()

    expected_hash = replay(show, load_trace(trace_path)).decision_hash()

    srv = make_server(doc=doc, rig=rig, port=0, config_paths=[ROOT / "examples"], cwd=tmp_path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        state = _post(
            port, "/api/hud/run", {"mode": "trace", "trace": str(trace_path), "milestone": 1}
        )
        assert state["decision_hash"] == expected_hash
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)
