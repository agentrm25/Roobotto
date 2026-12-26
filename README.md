# Roobotto

Roobotto is a planned open-source stage manager for live bands. It aims to follow
live audio and trigger preprogrammed MIDI cues while the band plays naturally,
without requiring a click track or backing track.

## Planned capabilities

- Follow song position and section changes while allowing for tempo variation.
- Coordinate Helix snapshots, lighting scenes, and video cues through MIDI.
- Support a single next-cue footswitch and manual override.
- Run audio following and cue control locally.

## Status

This repository contains the project foundation, config schemas, arrangement expansion and
the control spine: a deterministic cue engine, provenance and authority rules, a fired ledger
and an output supervisor (see [docs/safety-model.md](docs/safety-model.md)). Audio following
and real MIDI ports are not implemented yet. Physical outputs are off by default and nothing
here talks to real hardware.

```
uv run roobotto run --dry-run examples   # print the outputs a walkthrough would plan
uv run roobotto run --dry-run --replay recordings/synthetic/synthetic_anthem/nominal --milestone 5 examples   # the follower drives the engine; mock only
uv run roobotto ui                       # the local workbench in your browser (127.0.0.1 only)
uv run roobotto bench list               # the same bench worksheet, on the command line
uv run roobotto doctor                   # is this machine and config ready? each failure names a fix
uv run roobotto devices list             # MIDI ports and audio devices this machine sees; opens nothing
uv run roobotto midi-monitor             # listen-only MIDI input monitor with path labels (T-06)
uv run roobotto artnet-observe           # passive Art-Net UDP 6454 observer (T-06 P1)
uv run roobotto measure-latency --rig local/rig.yaml --command mvp.scene --value chorus --reference artnet --calibration-error-ms 0.5 --mock   # bench_verified only (T-06)
uv run roobotto synth render examples/songs/*.yaml --out recordings/synthetic   # synthetic takes + exact annotations
uv run roobotto replay features recordings/synthetic/synthetic_anthem/nominal --beats oracle   # causal features, block by block
uv run roobotto replay baseline recordings/synthetic/synthetic_anthem/drift --method B1   # score a baseline
uv run roobotto replay follow recordings/synthetic/synthetic_anthem/skip --reference recordings/synthetic/synthetic_anthem/nominal --propose examples   # the follower
uv run roobotto benchmark experiments/protocols/synthetic-pilot.yaml   # every method over the corpus: CSV, report, plots
uv run roobotto annotate import labels.txt --song song.yaml --take song/take --duration 120 --out annotations.json   # import & validate labels (T-09)
uv run roobotto record session local/sessions/take.yaml --out recordings/take-1   # capture (input only); then `record validate`
```

| Workbench screen | CLI equivalent |
|---|---|
| Bench worksheet | `roobotto bench list \| show \| record` |
| Doctor & devices + Live MIDI monitor | `roobotto doctor`, `roobotto devices list`, `roobotto midi-monitor` |
| Recorder | `roobotto record session`, `roobotto record validate` |
| Run & HUD | `roobotto run --dry-run [--replay <take>]` |

The stack is Python 3.12 with uv (ADR-002). The code is licensed Apache-2.0 (ADR-001).

## Planning

The [LLM Council report](Conceiving_the_Roobotto_Project-2026-10-16.html) captures
the initial research and design proposals. The [implementation plan](docs/implementation-plan.md)
turns them into tasks, and accepted decisions are in [docs/adr/](docs/adr/).

## Development

```
uv sync
uv run ruff check
uv run ruff format --check
uv run pyright
uv run pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md).

## Local files

Keep credentials in ignored environment files. Store rehearsal recordings in
`recordings/` and private show data in `local/`; these folders are ignored by Git.
Only add audio or other media that you have permission to share.
