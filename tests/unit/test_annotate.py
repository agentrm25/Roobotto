"""T-09: annotation import/export (Audacity & Sonic Visualiser), validation, human boundary
verification, evaluation-set gating, and P1 offline DTW draft propagation."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from roobotto.config.loader import load_config
from roobotto.config.song import Song
from roobotto.eval import annotate, benchmark, synth
from roobotto.eval.annotations import (
    AmbiguousInterval,
    Annotations,
    Bar,
    Beat,
    CueInstant,
    Deviation,
    Dropout,
    SyncBurst,
    TempoKnot,
    Visit,
)

ROOT = Path(__file__).parents[2]
ANTHEM = ROOT / "examples" / "songs" / "synthetic_anthem.yaml"


def _song() -> Song:
    model, issues = load_config(ANTHEM)
    assert not issues and isinstance(model, Song)
    return model


def _sample_annotations(song: Song, *, verified: bool = False) -> Annotations:
    sr = 48_000
    beat_s = 60.0 / song.tempo.nominal
    bar_s = song.beats_per_bar * beat_s
    v1_end = 4 * bar_s
    v2_end = v1_end + 8 * bar_s
    v3_end = v2_end + 8 * bar_s
    visits = [
        Visit(
            section="intro",
            visit=1,
            bars=4,
            start_s=0.0,
            end_s=v1_end,
            verified=verified,
            verified_by="randy" if verified else None,
            verified_at="2026-12-25" if verified else None,
        ),
        Visit(
            section="verse1",
            visit=1,
            bars=8,
            start_s=v1_end,
            end_s=v2_end,
            verified=verified,
            verified_by="randy" if verified else None,
            verified_at="2026-12-25" if verified else None,
        ),
        Visit(
            section="chorus1",
            visit=1,
            bars=8,
            start_s=v2_end,
            end_s=v3_end,
            deviation="repeat",
            verified=verified,
            verified_by="randy" if verified else None,
            verified_at="2026-12-25" if verified else None,
        ),
    ]
    bars: list[Bar] = []
    beats: list[Beat] = []
    for v in visits:
        for b in range(1, v.bars + 1):
            bs = v.start_s + (b - 1) * bar_s
            bars.append(
                Bar(
                    section=v.section, visit=v.visit, bar=b, start_s=bs, start_sample=round(bs * sr)
                )
            )
            for bt in range(1, song.beats_per_bar + 1):
                at = bs + (bt - 1) * beat_s
                beats.append(
                    Beat(
                        section=v.section,
                        visit=v.visit,
                        bar=b,
                        beat=bt,
                        at_s=at,
                        bpm=float(song.tempo.nominal),
                    )
                )
    return Annotations(
        kind="annotations",
        schema_version=0,
        take="synthetic_anthem/rehearsal-1",
        song=song.id,
        variation="rehearsal-1",
        synthetic=False,
        verified=verified,
        draft=False,
        sample_rate=sr,
        duration_s=v3_end + 1.0,
        sync_bursts=[
            SyncBurst(at_s=0.1, streams=["drums", "bass"]),
            SyncBurst(at_s=v3_end + 0.5, streams=["drums", "bass"]),
        ],
        visits=visits,
        bars=bars,
        beats=beats,
        tempo=[TempoKnot(at_s=0.0, bpm=float(song.tempo.nominal))],
        cues=[CueInstant(id="chorus1_scene", section="chorus1", visit=1, at_s=v2_end)],
        deviations=[
            Deviation(
                kind="repeat",
                at_s=v2_end,
                evidence_s=v2_end + beat_s,
                section="chorus1",
                visit=1,
                modeled=True,
                detail="chorus repeated early",
            )
        ],
        dropouts=[Dropout(stream="drums", start_s=v1_end, end_s=v1_end + 2 * bar_s)],
        ambiguous=[AmbiguousInterval(start_s=v2_end - beat_s, end_s=v2_end + beat_s, note="fill")],
        annotation_minutes=12.5,
    )


def test_audacity_round_trip(tmp_path: Path) -> None:
    song = _song()
    original = _sample_annotations(song, verified=False)
    label_path = tmp_path / "labels.txt"
    label_path.write_text(annotate.export_audacity(original), encoding="utf-8")

    imported = annotate.import_labels(
        label_path,
        song,
        take=original.take,
        sample_rate=original.sample_rate,
        duration_s=original.duration_s,
        fmt="audacity",
        annotation_minutes=12.5,
    )
    assert annotate.validate_annotations(imported, song) == []
    assert len(imported.visits) == len(original.visits)
    assert [(v.section, v.visit, v.bars, v.deviation) for v in imported.visits] == [
        (v.section, v.visit, v.bars, v.deviation) for v in original.visits
    ]
    assert len(imported.bars) == len(original.bars)
    assert len(imported.beats) == len(original.beats)
    assert len(imported.cues) == 1
    assert imported.cues[0].id == "chorus1_scene"
    assert abs(imported.cues[0].at_s - original.cues[0].at_s) < 1e-5
    assert len(imported.deviations) == 1
    dev = imported.deviations[0]
    assert dev.kind == "repeat" and dev.modeled is True
    assert (
        dev.evidence_s is not None
        and abs(dev.evidence_s - (original.deviations[0].evidence_s or 0)) < 1e-5
    )
    assert dev.detail == "chorus repeated early"
    assert len(imported.ambiguous) == 1
    assert imported.ambiguous[0].note == "fill"
    assert len(imported.dropouts) == 1
    assert imported.dropouts[0].stream == "drums"
    assert len(imported.sync_bursts) == 2
    assert imported.sync_bursts[0].streams == ["drums", "bass"]
    assert imported.verified is False
    assert imported.draft is False


def test_sonic_visualiser_round_trip(tmp_path: Path) -> None:
    song = _song()
    original = _sample_annotations(song, verified=False)
    label_path = tmp_path / "labels.csv"
    label_path.write_text(annotate.export_sonic_visualiser(original), encoding="utf-8")

    imported = annotate.import_labels(
        label_path,
        song,
        take=original.take,
        sample_rate=original.sample_rate,
        duration_s=original.duration_s,
        fmt="auto",
    )
    assert annotate.validate_annotations(imported, song) == []
    assert [v.section for v in imported.visits] == [v.section for v in original.visits]
    assert len(imported.bars) == len(original.bars)
    assert len(imported.beats) == len(original.beats)
    assert len(imported.cues) == len(original.cues)
    assert len(imported.deviations) == 1
    assert len(imported.ambiguous) == 1
    assert len(imported.dropouts) == 1
    assert len(imported.sync_bursts) == 2


def test_validation_rejects_bad_annotations() -> None:
    song = _song()
    base = _sample_annotations(song, verified=False)

    # Unknown section
    bad_sec = base.model_copy(
        update={
            "visits": [
                Visit(section="nope", visit=1, bars=4, start_s=0.0, end_s=4.0),
            ]
        }
    )
    assert any("unknown section" in e for e in annotate.validate_annotations(bad_sec, song))

    # Unknown cue
    bad_cue = base.model_copy(
        update={"cues": [CueInstant(id="ghost_cue", section="intro", visit=1, at_s=1.0)]}
    )
    assert any("unknown cue" in e for e in annotate.validate_annotations(bad_cue, song))

    # Overlapping visits
    overlap = base.model_copy(
        update={
            "visits": [
                Visit(section="intro", visit=1, bars=4, start_s=0.0, end_s=10.0),
                Visit(section="verse1", visit=1, bars=4, start_s=8.0, end_s=16.0),
            ]
        }
    )
    assert any("overlap" in e for e in annotate.validate_annotations(overlap, song))

    # Inverted ambiguous interval
    with pytest.raises(ValueError, match="start_s"):
        AmbiguousInterval(start_s=5.0, end_s=4.0, note="bad")

    # Draft cannot be marked verified (top-level or visit-level)
    with pytest.raises(ValueError, match="draft"):
        Annotations.model_validate(
            base.model_copy(update={"draft": True, "verified": True}).model_dump()
        )

    visit_verified = [
        base.visits[0].model_copy(update={"verified": True, "verified_by": "randy"}),
        *base.visits[1:],
    ]
    with pytest.raises(ValueError, match="draft"):
        Annotations.model_validate(
            base.model_copy(
                update={"draft": True, "verified": False, "visits": visit_verified}
            ).model_dump()
        )


def test_per_boundary_verification_and_evaluation_gate() -> None:
    song = _song()
    ann = _sample_annotations(song, verified=False)

    # Unverified human take is rejected from evaluation sets.
    with pytest.raises(annotate.AnnotationError, match="not human-verified"):
        annotate.check_evaluation_ready(ann)

    # Partial verification keeps top-level verified=False and still fails gate.
    partial = annotate.verify_boundaries(
        ann,
        verifier="randy",
        verified_at="2026-12-25",
        boundaries=[("intro", 1)],
    )
    assert partial.visits[0].verified is True
    assert partial.visits[1].verified is False
    assert partial.verified is False
    with pytest.raises(annotate.AnnotationError, match="unverified"):
        annotate.check_evaluation_ready(partial)

    # Full verification passes gate.
    full = annotate.verify_boundaries(ann, verifier="randy", verified_at="2026-12-25")
    assert full.verified is True
    assert all(v.verified and v.verified_by == "randy" for v in full.visits)
    annotate.check_evaluation_ready(full)

    # Synthetic takes are exempt from human verification (they are exact ground truth).
    syn = ann.model_copy(update={"synthetic": True, "verified": False})
    annotate.check_evaluation_ready(syn)


def test_dtw_propagate_produces_draft_that_cannot_be_evaluated(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    folders = synth.render_song_file(ANTHEM, corpus, ["nominal", "drift"], sample_rate=8_000)
    ref_dir, target_dir = folders[0], folders[1]

    draft = annotate.propagate_draft(ref_dir, target_dir, feed="chords", block=512)
    assert draft.draft is True
    assert draft.verified is False
    assert draft.synthetic is False
    assert all(not v.verified and v.verified_by is None for v in draft.visits)
    assert len(draft.visits) == len(synth.read_take(ref_dir).annotations.visits)

    # Draft cannot be verified directly or enter evaluation.
    with pytest.raises(annotate.AnnotationError, match="draft"):
        annotate.verify_boundaries(draft, verifier="randy")
    with pytest.raises(annotate.AnnotationError, match="draft"):
        annotate.check_evaluation_ready(draft)

    # Overwrite target take's annotations with the draft and verify benchmark rejects it.
    (target_dir / "annotations.json").write_text(
        draft.model_dump_json(indent=1) + "\n", encoding="utf-8"
    )
    # Also mark manifest non-synthetic to mimic a real take.
    manifest_data: dict[str, Any] = yaml.safe_load(
        (target_dir / "manifest.json").read_text(encoding="utf-8")
    )
    manifest_data["take_type"] = "rehearsal"
    import json

    (target_dir / "manifest.json").write_text(
        json.dumps(manifest_data, indent=1) + "\n", encoding="utf-8"
    )
    protocol_path = tmp_path / "proto.yaml"
    protocol_path.write_text(
        yaml.safe_dump(
            {
                "kind": "protocol",
                "schema_version": 0,
                "id": "draft_reject",
                "title": "Draft Reject",
                "label": "pilot",
                "corpus": {"root": str(corpus), "songs": ["synthetic_anthem"], "takes": ["drift"]},
                "reference": "nominal",
                "block": 512,
                "methods": ["B0"],
                "out": str(tmp_path / "out"),
            }
        ),
        encoding="utf-8",
    )
    proto = benchmark.load_protocol(protocol_path)
    with pytest.raises(benchmark.BenchmarkError, match="draft"):
        benchmark.run_benchmark(proto, repo=tmp_path)


def test_benchmark_rejects_unverified_human_take(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    folders = synth.render_song_file(ANTHEM, corpus, ["nominal"], sample_rate=8_000)
    take_dir = folders[0]
    ann = synth.read_take(take_dir).annotations
    unverified = ann.model_copy(update={"synthetic": False, "verified": False})
    (take_dir / "annotations.json").write_text(
        unverified.model_dump_json(indent=1) + "\n", encoding="utf-8"
    )
    protocol_path = tmp_path / "proto.yaml"
    protocol_path.write_text(
        yaml.safe_dump(
            {
                "kind": "protocol",
                "schema_version": 0,
                "id": "unverified_reject",
                "title": "Unverified Reject",
                "label": "pilot",
                "corpus": {
                    "root": str(corpus),
                    "songs": ["synthetic_anthem"],
                    "takes": ["nominal"],
                },
                "reference": "nominal",
                "block": 512,
                "methods": ["B0"],
                "out": str(tmp_path / "out"),
            }
        ),
        encoding="utf-8",
    )
    proto = benchmark.load_protocol(protocol_path)
    with pytest.raises(benchmark.BenchmarkError, match="not human-verified"):
        benchmark.run_benchmark(proto, repo=tmp_path)


def test_cli_annotate_import_validate_verify_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from roobotto.cli import main

    song = _song()
    original = _sample_annotations(song, verified=False)
    labels = tmp_path / "in.txt"
    labels.write_text(annotate.export_audacity(original), encoding="utf-8")
    out_json = tmp_path / "annotations.json"
    out_labels = tmp_path / "out.txt"

    rc = main(
        [
            "annotate",
            "import",
            str(labels),
            "--song",
            str(ANTHEM),
            "--take",
            "synthetic_anthem/take-1",
            "--sample-rate",
            "48000",
            "--duration",
            str(original.duration_s),
            "--out",
            str(out_json),
        ]
    )
    assert rc == 0
    assert out_json.is_file()

    assert main(["annotate", "validate", str(out_json), "--song", str(ANTHEM)]) == 0
    assert main(["annotate", "validate", str(out_json), "--song", str(ANTHEM), "--eval"]) == 1
    assert main(["annotate", "verify", str(out_json), "--by", "randy", "--date", "2026-12-25"]) == 0
    assert main(["annotate", "validate", str(out_json), "--song", str(ANTHEM), "--eval"]) == 0
    assert (
        main(
            ["annotate", "export", str(out_json), "--format", "audacity", "--out", str(out_labels)]
        )
        == 0
    )
    assert out_labels.is_file() and "section:intro" in out_labels.read_text(encoding="utf-8")
