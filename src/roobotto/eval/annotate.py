"""Annotation import, validation, human verification and draft propagation (T-09, plan Section 9).

- **P0:** Import label tracks from Audacity (TSV) or Sonic Visualiser (CSV/TSV) into
  ``Annotations`` covering every Section 9 ground-truth item: section visits, bar lines,
  beats, intended cue instants, deviation points (with optional first-evidence time), dropouts,
  sync bursts, and ambiguous intervals. Validate against the song file and record per-boundary
  human verification. Evaluation sets accept only human-verified boundaries (or exact synthetic
  takes); drafts are always rejected.
- **P1:** Propagate draft labels from a reference take to a target take by offline cosine-DTW
  on causal chroma features. Drafts stay ``draft=True, verified=False`` and can never be marked
  verified or enter an evaluation set.
"""

import csv
import io
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import numpy as np
import numpy.typing as npt

from roobotto.config.song import Song
from roobotto.eval import replay
from roobotto.eval.annotations import (
    AmbiguousInterval,
    Annotations,
    Bar,
    Beat,
    CueInstant,
    Deviation,
    Dropout,
    Stream,
    SyncBurst,
    TempoKnot,
    Visit,
)

LabelFormat = Literal["auto", "audacity", "sv"]
Array = npt.NDArray[np.float64]

_VALID_STREAMS = frozenset({"drums", "bass", "chords", "vocal", "room", "guitar", "helix"})
_VALID_DEVIATIONS = frozenset({"repeat", "skip", "extend"})


class AnnotationError(ValueError):
    pass


@dataclass(frozen=True)
class RawLabel:
    start_s: float
    end_s: float
    text: str


# --- Parsing ---


def _detect_format(text: str, path: Path | None) -> Literal["audacity", "sv"]:
    if path is not None and path.suffix.lower() == ".csv":
        return "sv"
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        upper = stripped.upper()
        if upper.startswith("TIME,") or upper.startswith("TIME\t"):
            return "sv"
        if "," in stripped and "\t" not in stripped:
            return "sv"
        return "audacity"
    return "audacity"


def parse_audacity(text: str) -> list[RawLabel]:
    """Parse Audacity label track TSV: ``start<tab>end<tab>label`` or ``start<tab>label``."""
    labels: list[RawLabel] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("\\"):
            continue
        parts = stripped.split("\t")
        if len(parts) < 2:
            raise AnnotationError(f"audacity line {lineno}: expected tab-separated columns")
        try:
            start = float(parts[0])
            if len(parts) >= 3:
                end = float(parts[1])
                label = "\t".join(parts[2:]).strip()
            else:
                end = start
                label = parts[1].strip()
        except ValueError as exc:
            raise AnnotationError(f"audacity line {lineno}: bad timestamp") from exc
        if label:
            labels.append(RawLabel(start, end, label))
    return labels


def parse_sonic_visualiser(text: str) -> list[RawLabel]:
    """Parse Sonic Visualiser CSV/TSV with optional header (TIME,[VALUE,][DURATION,]LABEL)."""
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        return []
    delim = "\t" if "\t" in lines[0] and "," not in lines[0] else ","
    reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=delim)
    rows = list(reader)
    if not rows:
        return []
    header = [h.strip().upper() for h in rows[0]]
    start_idx = 0
    time_col = 0
    dur_col: int | None = None
    label_col: int | None = None
    if header and header[0] == "TIME":
        start_idx = 1
        time_col = 0
        if "DURATION" in header:
            dur_col = header.index("DURATION")
        label_col = header.index("LABEL") if "LABEL" in header else len(header) - 1
    labels: list[RawLabel] = []
    for offset, row in enumerate(rows[start_idx:], start=start_idx + 1):
        if not row:
            continue
        try:
            start = float(row[time_col].strip())
        except (ValueError, IndexError) as exc:
            raise AnnotationError(f"sv line {offset}: bad TIME value") from exc
        if label_col is not None:
            dur = float(row[dur_col].strip()) if dur_col is not None and dur_col < len(row) else 0.0
            label = row[label_col].strip() if label_col < len(row) else ""
        elif len(row) == 2:
            dur = 0.0
            label = row[1].strip()
        elif len(row) == 3:
            # TIME, DURATION_or_VALUE, LABEL — treat col 1 as duration if non-empty
            try:
                dur = float(row[1].strip())
            except ValueError:
                dur = 0.0
            label = row[2].strip()
        else:
            # TIME, VALUE, DURATION, LABEL
            try:
                dur = float(row[2].strip())
            except ValueError:
                dur = 0.0
            label = row[3].strip()
        if label:
            labels.append(RawLabel(start, start + max(0.0, dur), label))
    return labels


def _split_attrs(text: str) -> tuple[str, dict[str, str], list[str]]:
    """Split ``head|k=v|free`` into ``(head, {k: v}, [free])``."""
    parts = [p.strip() for p in text.split("|")]
    head = parts[0]
    attrs: dict[str, str] = {}
    free: list[str] = []
    for item in parts[1:]:
        if "=" in item:
            k, v = item.split("=", 1)
            attrs[k.strip().lower()] = v.strip()
        elif item:
            free.append(item)
    return head, attrs, free


def _find_visit_for(visits: Sequence[Visit], t_s: float) -> Visit | None:
    for v in visits:
        if v.start_s - 1e-6 <= t_s < v.end_s - 1e-6:
            return v
    return visits[-1] if visits else None


def import_labels(
    path: Path,
    song: Song,
    *,
    take: str,
    sample_rate: int,
    duration_s: float,
    fmt: LabelFormat = "auto",
    verified_by: str | None = None,
    verified_at: str | None = None,
    boundaries_to_verify: Sequence[tuple[str, int]] | None = None,
    annotation_minutes: float | None = None,
) -> Annotations:
    """Import Audacity or Sonic Visualiser labels into a validated ``Annotations`` model."""
    text = path.read_text(encoding="utf-8")
    chosen = _detect_format(text, path) if fmt == "auto" else fmt
    raw = parse_audacity(text) if chosen == "audacity" else parse_sonic_visualiser(text)
    if not raw:
        raise AnnotationError(f"{path}: no labels found")

    section_labels: list[
        tuple[RawLabel, str, int | None, Literal["repeat", "skip", "extend"] | None]
    ] = []
    bar_labels: list[tuple[RawLabel, str | None, int | None, int | None]] = []
    beat_labels: list[
        tuple[RawLabel, str | None, int | None, int | None, int | None, float | None]
    ] = []
    cue_labels: list[tuple[RawLabel, str, str | None, int | None]] = []
    dev_labels: list[tuple[RawLabel, list[str], dict[str, str], list[str]]] = []
    ambiguous: list[AmbiguousInterval] = []
    bursts: list[SyncBurst] = []
    dropouts: list[Dropout] = []

    for lab in raw:
        head, attrs, free = _split_attrs(lab.text)
        tokens = head.split(":")
        kind = tokens[0].lower()
        if kind == "section":
            if len(tokens) < 2 or not tokens[1]:
                raise AnnotationError(f"bad section label: '{lab.text}'")
            sec_id = tokens[1]
            visit_num = int(tokens[2]) if len(tokens) >= 3 and tokens[2] else None
            dev_raw = attrs.get("deviation")
            dev_val: Literal["repeat", "skip", "extend"] | None = None
            if dev_raw is not None:
                if dev_raw not in _VALID_DEVIATIONS:
                    raise AnnotationError(f"unknown deviation '{dev_raw}' in '{lab.text}'")
                dev_val = cast(Literal["repeat", "skip", "extend"], dev_raw)
            section_labels.append((lab, sec_id, visit_num, dev_val))
        elif kind == "bar":
            sec = tokens[1] if len(tokens) >= 2 and tokens[1] else None
            vis = int(tokens[2]) if len(tokens) >= 3 and tokens[2] else None
            bar_n = int(tokens[3]) if len(tokens) >= 4 and tokens[3] else None
            bar_labels.append((lab, sec, vis, bar_n))
        elif kind == "beat":
            sec = tokens[1] if len(tokens) >= 2 and tokens[1] else None
            vis = int(tokens[2]) if len(tokens) >= 3 and tokens[2] else None
            bar_n = int(tokens[3]) if len(tokens) >= 4 and tokens[3] else None
            bt_n = int(tokens[4]) if len(tokens) >= 5 and tokens[4] else None
            bpm = float(attrs["bpm"]) if "bpm" in attrs else None
            beat_labels.append((lab, sec, vis, bar_n, bt_n, bpm))
        elif kind == "cue":
            if len(tokens) < 2 or not tokens[1]:
                raise AnnotationError(f"bad cue label: '{lab.text}'")
            cue_id = tokens[1]
            sec = tokens[2] if len(tokens) >= 3 and tokens[2] else None
            vis = int(tokens[3]) if len(tokens) >= 4 and tokens[3] else None
            cue_labels.append((lab, cue_id, sec, vis))
        elif kind == "deviation":
            if len(tokens) < 3 or tokens[1] not in _VALID_DEVIATIONS:
                raise AnnotationError(f"bad deviation label: '{lab.text}'")
            dev_labels.append((lab, tokens, attrs, free))
        elif kind == "ambiguous":
            note = ":".join(tokens[1:]) if len(tokens) >= 2 else (free[0] if free else "")
            if lab.end_s <= lab.start_s:
                raise AnnotationError(
                    f"ambiguous label must be a region (end > start): '{lab.text}'"
                )
            ambiguous.append(AmbiguousInterval(start_s=lab.start_s, end_s=lab.end_s, note=note))
        elif kind == "burst":
            stream_tokens = (
                [s.strip() for s in tokens[1].split(",") if s.strip()] if len(tokens) >= 2 else []
            )
            for s in stream_tokens:
                if s not in _VALID_STREAMS:
                    raise AnnotationError(f"unknown stream '{s}' in burst label '{lab.text}'")
            bursts.append(SyncBurst(at_s=lab.start_s, streams=cast(list[Stream], stream_tokens)))
        elif kind == "dropout":
            if len(tokens) < 2 or tokens[1] not in _VALID_STREAMS:
                raise AnnotationError(f"bad dropout label: '{lab.text}'")
            if lab.end_s <= lab.start_s:
                raise AnnotationError(f"dropout label must be a region (end > start): '{lab.text}'")
            dropouts.append(
                Dropout(stream=cast(Stream, tokens[1]), start_s=lab.start_s, end_s=lab.end_s)
            )
        else:
            raise AnnotationError(f"unknown label prefix '{kind}' in '{lab.text}'")

    if not section_labels:
        raise AnnotationError(f"{path}: at least one section:<id> label is required")

    # Sort section labels and build Visits.
    section_labels.sort(key=lambda item: item[0].start_s)
    visit_counts: dict[str, int] = {}
    spec_bars = {s.id: s.bars for s in song.sections}
    provisional_visits: list[
        tuple[str, int, float, float, Literal["repeat", "skip", "extend"] | None]
    ] = []
    for idx, (lab, sec_id, explicit_visit, dev_val) in enumerate(section_labels):
        vnum = explicit_visit if explicit_visit is not None else visit_counts.get(sec_id, 0) + 1
        visit_counts[sec_id] = max(visit_counts.get(sec_id, 0), vnum)
        end_s = lab.end_s
        if end_s <= lab.start_s:
            end_s = (
                section_labels[idx + 1][0].start_s if idx + 1 < len(section_labels) else duration_s
            )
        provisional_visits.append((sec_id, vnum, lab.start_s, end_s, dev_val))

    # Count bars per visit from bar labels if present, else fall back to song spec.
    raw_bar_counts: dict[tuple[str, int], int] = {}
    bars: list[Bar] = []
    temp_visits = [
        Visit(section=s, visit=v, bars=spec_bars.get(s, 1), start_s=st, end_s=en, deviation=dv)
        for s, v, st, en, dv in provisional_visits
    ]
    for lab, sec, vis, bar_n in sorted(bar_labels, key=lambda x: x[0].start_s):
        owner = _find_visit_for(temp_visits, lab.start_s)
        sec_id = sec or (owner.section if owner else temp_visits[0].section)
        vis_num = vis or (owner.visit if owner else temp_visits[0].visit)
        key = (sec_id, vis_num)
        raw_bar_counts[key] = raw_bar_counts.get(key, 0) + 1
        b_num = bar_n if bar_n is not None else raw_bar_counts[key]
        bars.append(
            Bar(
                section=sec_id,
                visit=vis_num,
                bar=b_num,
                start_s=lab.start_s,
                start_sample=max(0, round(lab.start_s * sample_rate)),
            )
        )

    visits = [
        Visit(
            section=s,
            visit=v,
            bars=max(1, raw_bar_counts.get((s, v), spec_bars.get(s, 1))),
            start_s=st,
            end_s=en,
            deviation=dv,
        )
        for s, v, st, en, dv in provisional_visits
    ]

    # Beats & tempo knots.
    sorted_beats = sorted(beat_labels, key=lambda x: x[0].start_s)
    beats: list[Beat] = []
    beat_counts: dict[tuple[str, int, int], int] = {}
    for idx, (lab, sec, vis, bar_n, bt_n, explicit_bpm) in enumerate(sorted_beats):
        owner = _find_visit_for(visits, lab.start_s)
        sec_id = sec or (owner.section if owner else visits[0].section)
        vis_num = vis or (owner.visit if owner else visits[0].visit)
        b_num = bar_n if bar_n is not None else 1
        bkey = (sec_id, vis_num, b_num)
        beat_counts[bkey] = beat_counts.get(bkey, 0) + 1
        bt_num = bt_n if bt_n is not None else beat_counts[bkey]
        if explicit_bpm is not None:
            bpm = explicit_bpm
        elif idx + 1 < len(sorted_beats) and sorted_beats[idx + 1][0].start_s > lab.start_s:
            bpm = round(60.0 / (sorted_beats[idx + 1][0].start_s - lab.start_s), 3)
        elif beats:
            bpm = beats[-1].bpm
        else:
            bpm = float(song.tempo.nominal)
        beats.append(
            Beat(section=sec_id, visit=vis_num, bar=b_num, beat=bt_num, at_s=lab.start_s, bpm=bpm)
        )

    tempo: list[TempoKnot] = []
    if beats:
        for bt in beats:
            if not tempo or abs(bt.bpm - tempo[-1].bpm) > 0.25:
                tempo.append(TempoKnot(at_s=bt.at_s, bpm=bt.bpm))
    else:
        tempo.append(TempoKnot(at_s=0.0, bpm=float(song.tempo.nominal)))

    cues: list[CueInstant] = []
    for lab, cue_id, sec, vis in sorted(cue_labels, key=lambda x: x[0].start_s):
        owner = _find_visit_for(visits, lab.start_s)
        sec_id = sec or (owner.section if owner else visits[0].section)
        vis_num = vis or (owner.visit if owner else visits[0].visit)
        cues.append(CueInstant(id=cue_id, section=sec_id, visit=vis_num, at_s=lab.start_s))

    deviations: list[Deviation] = []
    for lab, tokens, attrs, free in sorted(dev_labels, key=lambda x: x[0].start_s):
        dkind = cast(Literal["repeat", "skip", "extend"], tokens[1])
        sec_id = tokens[2]
        vis_num = int(tokens[3]) if len(tokens) >= 4 and tokens[3] else 1
        evidence_s = float(attrs["evidence"]) if "evidence" in attrs else None
        modeled_raw = attrs.get("modeled", "false").lower()
        modeled = modeled_raw in ("true", "1", "yes")
        detail = free[0] if free else attrs.get("detail", f"{dkind} at {sec_id}")
        deviations.append(
            Deviation(
                kind=dkind,
                at_s=lab.start_s,
                evidence_s=evidence_s,
                section=sec_id,
                visit=vis_num,
                modeled=modeled,
                detail=detail,
            )
        )

    ann = Annotations(
        kind="annotations",
        schema_version=0,
        take=take,
        song=song.id,
        synthetic=False,
        verified=False,
        draft=False,
        sample_rate=sample_rate,
        duration_s=duration_s,
        sync_bursts=sorted(bursts, key=lambda b: b.at_s),
        visits=visits,
        bars=bars,
        beats=beats,
        tempo=tempo,
        cues=cues,
        deviations=deviations,
        dropouts=sorted(dropouts, key=lambda d: d.start_s),
        ambiguous=sorted(ambiguous, key=lambda a: a.start_s),
        annotation_minutes=annotation_minutes,
    )
    errors = validate_annotations(ann, song)
    if errors:
        raise AnnotationError("invalid annotations:\n" + "\n".join(errors))
    if verified_by is not None:
        ann = verify_boundaries(
            ann,
            verifier=verified_by,
            verified_at=verified_at,
            boundaries=boundaries_to_verify,
        )
    return ann


# --- Exporting ---


def _label_rows(ann: Annotations) -> list[RawLabel]:
    rows: list[RawLabel] = []
    for v in ann.visits:
        text = f"section:{v.section}:{v.visit}"
        if v.deviation is not None:
            text += f"|deviation={v.deviation}"
        rows.append(RawLabel(v.start_s, v.end_s, text))
    for b in ann.bars:
        rows.append(RawLabel(b.start_s, b.start_s, f"bar:{b.section}:{b.visit}:{b.bar}"))
    for bt in ann.beats:
        rows.append(
            RawLabel(
                bt.at_s,
                bt.at_s,
                f"beat:{bt.section}:{bt.visit}:{bt.bar}:{bt.beat}|bpm={bt.bpm:.3f}",
            )
        )
    for c in ann.cues:
        rows.append(RawLabel(c.at_s, c.at_s, f"cue:{c.id}:{c.section}:{c.visit}"))
    for d in ann.deviations:
        parts = [
            f"deviation:{d.kind}:{d.section}:{d.visit}",
            f"modeled={'true' if d.modeled else 'false'}",
        ]
        if d.evidence_s is not None:
            parts.append(f"evidence={d.evidence_s:.6f}")
        if d.detail:
            parts.append(d.detail)
        rows.append(RawLabel(d.at_s, d.at_s, "|".join(parts)))
    for a in ann.ambiguous:
        text = f"ambiguous:{a.note}" if a.note else "ambiguous"
        rows.append(RawLabel(a.start_s, a.end_s, text))
    for sb in ann.sync_bursts:
        rows.append(RawLabel(sb.at_s, sb.at_s, f"burst:{','.join(sb.streams)}"))
    for dr in ann.dropouts:
        rows.append(RawLabel(dr.start_s, dr.end_s, f"dropout:{dr.stream}"))
    rows.sort(key=lambda r: (r.start_s, r.text))
    return rows


def export_audacity(annotations: Annotations) -> str:
    return "".join(f"{r.start_s:.6f}\t{r.end_s:.6f}\t{r.text}\n" for r in _label_rows(annotations))


def export_sonic_visualiser(annotations: Annotations) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["TIME", "DURATION", "LABEL"])
    for r in _label_rows(annotations):
        dur = max(0.0, r.end_s - r.start_s)
        writer.writerow([f"{r.start_s:.6f}", f"{dur:.6f}", r.text])
    return buf.getvalue()


# --- Validation & verification ---


def validate_annotations(annotations: Annotations, song: Song) -> list[str]:
    """Return every structural problem with ``annotations`` relative to ``song``."""
    errors: list[str] = []
    if annotations.song != song.id:
        errors.append(f"annotations song '{annotations.song}' does not match '{song.id}'")
    sections = {s.id for s in song.sections}
    cues = {c.id for c in song.cues}
    if not annotations.visits:
        errors.append("no section visits")
    prev_end = -1.0
    seen_visits: set[tuple[str, int]] = set()
    for v in annotations.visits:
        if v.section not in sections:
            errors.append(f"unknown section '{v.section}'")
        if v.start_s < 0 or v.end_s <= v.start_s:
            errors.append(f"visit {v.section}#{v.visit} has invalid range {v.start_s}..{v.end_s}")
        if v.end_s > annotations.duration_s + 1e-3:
            errors.append(
                f"visit {v.section}#{v.visit} ends at {v.end_s:.3f}s past duration "
                f"{annotations.duration_s:.3f}s"
            )
        if v.start_s < prev_end - 1e-4:
            errors.append(f"visit {v.section}#{v.visit} overlaps previous visit")
        if (v.section, v.visit) in seen_visits:
            errors.append(f"duplicate visit {v.section}#{v.visit}")
        seen_visits.add((v.section, v.visit))
        prev_end = v.end_s
    for c in annotations.cues:
        if c.id not in cues:
            errors.append(f"unknown cue '{c.id}'")
    for b in annotations.bars:
        if b.section not in sections:
            errors.append(f"bar references unknown section '{b.section}'")
    for bt in annotations.beats:
        if bt.section not in sections:
            errors.append(f"beat references unknown section '{bt.section}'")
        if bt.bpm <= 0:
            errors.append(f"beat {bt.section}#{bt.visit} {bt.bar}.{bt.beat} has non-positive bpm")
    for a in annotations.ambiguous:
        if a.end_s > annotations.duration_s + 1e-3:
            errors.append(f"ambiguous interval ends past duration ({a.end_s:.3f}s)")
    if annotations.draft and (annotations.verified or any(v.verified for v in annotations.visits)):
        errors.append("draft annotations cannot be verified")
    return errors


def verify_boundaries(
    annotations: Annotations,
    *,
    verifier: str,
    verified_at: str | None = None,
    boundaries: Sequence[tuple[str, int]] | None = None,
) -> Annotations:
    """Record human verification on all or selected ``(section, visit)`` boundaries."""
    if annotations.draft:
        raise AnnotationError("draft annotations cannot be marked verified; import human labels")
    who = verifier.strip()
    if not who:
        raise AnnotationError("verifier name must not be empty")
    targets = set(boundaries) if boundaries is not None else None
    updated: list[Visit] = []
    matched: set[tuple[str, int]] = set()
    for v in annotations.visits:
        key = (v.section, v.visit)
        if targets is None or key in targets:
            matched.add(key)
            updated.append(
                v.model_copy(
                    update={"verified": True, "verified_by": who, "verified_at": verified_at}
                )
            )
        else:
            updated.append(v)
    if targets is not None:
        missing = sorted(targets - matched)
        if missing:
            raise AnnotationError(f"unknown boundary(ies): {missing}")
    all_verified = bool(updated) and all(v.verified and v.verified_by for v in updated)
    return annotations.model_copy(update={"visits": updated, "verified": all_verified})


def check_evaluation_ready(annotations: Annotations) -> None:
    """Raise ``AnnotationError`` if ``annotations`` cannot enter an evaluation set (T-09)."""
    if annotations.draft:
        raise AnnotationError(
            f"take '{annotations.take}' uses draft annotations; drafts never enter evaluation sets"
        )
    if annotations.synthetic:
        return
    if not annotations.verified:
        unverified = [f"{v.section}#{v.visit}" for v in annotations.visits if not v.verified]
        if unverified:
            raise AnnotationError(
                f"take '{annotations.take}' is not human-verified; unverified boundaries: "
                + ", ".join(unverified)
            )
        raise AnnotationError(f"take '{annotations.take}' is not human-verified")
    missing = [
        f"{v.section}#{v.visit}" for v in annotations.visits if not (v.verified and v.verified_by)
    ]
    if missing:
        raise AnnotationError(
            f"take '{annotations.take}' has unverified boundaries: {', '.join(missing)}"
        )


# --- P1: Offline DTW draft propagation ---


def _chroma_series(take_dir: Path, feed: str, block: int) -> tuple[Array, Array]:
    run = replay.replay_take(take_dir, block=block, feeds=[feed], beats="none")
    times: list[float] = []
    chromas: list[list[float]] = []
    for rec in run.records:
        if rec["type"] == "features" and rec["feed"] == feed:
            times.append(float(rec["t_ns"]) / 1_000_000_000.0)
            chromas.append([float(x) for x in rec["chroma"]])
    if not chromas:
        raise AnnotationError(f"no chroma frames extracted from {take_dir} feed '{feed}'")
    return np.asarray(times, dtype=np.float64), np.asarray(chromas, dtype=np.float64)


def _cosine_cost(a: Array, b: Array) -> Array:
    a_norm = a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-9)
    b_norm = b / np.maximum(np.linalg.norm(b, axis=1, keepdims=True), 1e-9)
    sim = np.clip(a_norm @ b_norm.T, -1.0, 1.0)
    return 1.0 - sim


def _dtw_path(cost: Array) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.int64]]:
    n, m = cost.shape
    acc = np.full((n + 1, m + 1), np.inf, dtype=np.float64)
    acc[0, 0] = 0.0
    for i in range(1, n + 1):
        row = cost[i - 1]
        for j in range(1, m + 1):
            acc[i, j] = row[j - 1] + min(acc[i - 1, j], acc[i, j - 1], acc[i - 1, j - 1])
    i, j = n, m
    pi: list[int] = []
    pj: list[int] = []
    while i > 0 and j > 0:
        pi.append(i - 1)
        pj.append(j - 1)
        step = int(np.argmin((acc[i - 1, j - 1], acc[i - 1, j], acc[i, j - 1])))
        if step == 0:
            i -= 1
            j -= 1
        elif step == 1:
            i -= 1
        else:
            j -= 1
    pi.reverse()
    pj.reverse()
    return np.asarray(pi, dtype=np.int64), np.asarray(pj, dtype=np.int64)


def propagate_draft(
    reference_take: Path,
    target_take: Path,
    *,
    feed: str = "chords",
    block: int = 512,
) -> Annotations:
    """Propagate draft labels from ``reference_take`` to ``target_take`` via offline DTW.

    The result is always ``draft=True, verified=False, synthetic=False`` with every visit
    unverified, so it can never enter an evaluation set.
    """
    ref_take = replay.read_take(reference_take)
    tgt_take = replay.read_take(target_take)
    shared = [f for f in ref_take.manifest.channels if f in tgt_take.manifest.channels]
    chosen = feed if feed in shared else (shared[0] if shared else "")
    if not chosen:
        raise AnnotationError("reference and target takes share no audio streams")

    ref_t, ref_c = _chroma_series(reference_take, chosen, block)
    tgt_t, tgt_c = _chroma_series(target_take, chosen, block)
    pi, pj = _dtw_path(_cosine_cost(ref_c, tgt_c))
    # Build a monotonic map from reference time -> target time (mean target time per ref frame).
    ref_map_t: list[float] = []
    tgt_map_t: list[float] = []
    for k in range(len(ref_t)):
        matches = pj[pi == k]
        if len(matches):
            ref_map_t.append(float(ref_t[k]))
            tgt_map_t.append(float(np.mean(tgt_t[matches])))
    ref_axis = np.asarray(ref_map_t, dtype=np.float64)
    tgt_axis = np.maximum.accumulate(np.asarray(tgt_map_t, dtype=np.float64))
    duration_s = float(tgt_take.annotations.duration_s)
    rate = int(tgt_take.manifest.sample_rate)

    def warp(t_s: float) -> float:
        return float(np.clip(np.interp(t_s, ref_axis, tgt_axis), 0.0, duration_s))

    ref_ann = ref_take.annotations
    visits = [
        Visit(
            section=v.section,
            visit=v.visit,
            bars=v.bars,
            start_s=warp(v.start_s),
            end_s=max(warp(v.start_s) + 1e-3, warp(v.end_s)),
            deviation=v.deviation,
            verified=False,
            verified_by=None,
            verified_at=None,
        )
        for v in ref_ann.visits
    ]
    bars = [
        Bar(
            section=b.section,
            visit=b.visit,
            bar=b.bar,
            start_s=warp(b.start_s),
            start_sample=max(0, round(warp(b.start_s) * rate)),
        )
        for b in ref_ann.bars
    ]
    beats = [
        Beat(
            section=bt.section,
            visit=bt.visit,
            bar=bt.bar,
            beat=bt.beat,
            at_s=warp(bt.at_s),
            bpm=bt.bpm,
        )
        for bt in ref_ann.beats
    ]
    cues = [
        CueInstant(id=c.id, section=c.section, visit=c.visit, at_s=warp(c.at_s))
        for c in ref_ann.cues
    ]
    tempo = [
        TempoKnot(at_s=k.at_s if k.at_s == 0.0 else warp(k.at_s), bpm=k.bpm) for k in ref_ann.tempo
    ]
    bursts = [SyncBurst(at_s=warp(sb.at_s), streams=list(sb.streams)) for sb in ref_ann.sync_bursts]
    return Annotations(
        kind="annotations",
        schema_version=0,
        take=tgt_take.manifest.take,
        song=tgt_take.manifest.song,
        variation=tgt_take.manifest.variation,
        synthetic=False,
        verified=False,
        draft=True,
        sample_rate=rate,
        duration_s=duration_s,
        sync_bursts=bursts,
        visits=visits,
        bars=bars,
        beats=beats,
        tempo=tempo,
        cues=cues,
    )


def loads_annotations(path: Path) -> Annotations:
    return Annotations.model_validate_json(path.read_text(encoding="utf-8"))


def save_annotations(annotations: Annotations, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(annotations.model_dump_json(indent=1) + "\n", encoding="utf-8")
    return path
