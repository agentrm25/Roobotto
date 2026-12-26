# TO-T-09 — Pilot take annotation and human boundary verification

| Field | Value |
|---|---|
| Serves | [T-09 Annotation import and propagation](../implementation-plan.md#appendix-b--phase-0-task-cards) (P0 done-when: human-verified boundaries; day-14 item 5) |
| Revision | 1 (2026-12-25) |
| Estimated time | 45–90 minutes per take (record actual minutes for risk R12), plus 10 minutes setup |
| People needed | Randy (primary annotator); second bandmate annotates at least 20% of takes (full study) |
| Location | Quiet desk with headphones |

## 1. Purpose
Create human-verified `annotations.json` files for each recorded pilot take using Audacity or
Sonic Visualiser label tracks. Unblocks evaluation of B0, B1, and the bar-grid follower on real
pilot takes (`roobotto benchmark`).

## 2. Safety
- **NOTE** This TO uses recorded audio only. No MIDI hardware or stage volume is involved.
- **CAUTION** Keep all rehearsal audio and private lyric notes under `recordings/` or `local/`
  (never commit them). Only `corpus/` manifests and annotations are committed (ADR-008).
- **NOTE** Use headphones at a comfortable level.

## 3. Prerequisites
- **Equipment:** Mac and headphones.
- **Software:** Audacity or Sonic Visualiser; Roobotto on `main` (after T-09 PR merges).
- **Prior TOs:** TO-T-07 executed; pilot takes recorded under `recordings/<song>/<take>/`.
- **Backups:** Verify each take folder has `manifest.json` and `alignment.json`.

## 4. Initial state
- Pilot take folders exist under `recordings/<song>/<take>/` with `corrected/` copies (if drift
  exceeded 1 ms) and `song.yaml` in `local/songs/` or `examples/songs/`.
- Timer ready to record actual annotation duration (`RECORD → annotation_minutes`).

## 5. Procedure
1. **Do:** start a timer and open the take's `drums.flac` (and `chords.flac`, `vocal.flac`) in
   Audacity or Sonic Visualiser. Use `corrected/` copies for annotation only (plan Section 9).
   **Expect:** waveforms align with the sync bursts at start and end.
   **If not:** check `alignment.json` and mark misaligned intervals `ambiguous:<note>`.
2. **Do:** add a label track marking every required Section 9 item using these prefixes:
   - `section:<id>:<visit>` (region or point; add `|deviation=repeat|skip|extend` if deviant)
   - `bar:<section>:<visit>:<bar>` (point at each boundary bar line)
   - `beat:<section>:<visit>:<bar>:<beat>` (point near cue boundaries; optional `|bpm=<f>`)
   - `cue:<cue_id>:<section>:<visit>` (intended cue instant)
   - `deviation:<kind>:<section>:<visit>|modeled=true|false|evidence=<sec>|<detail>`
   - `ambiguous:<note>` (region where timing or label is uncertain)
   - `burst:<streams_csv>` (start/end sync burst)
   - `dropout:<stream>` (region where a stream dropped out)
   **Expect:** every section visit, cue, deviation, and sync burst has a label.
   **If not:** mark uncertain spans as `ambiguous:<note>` rather than guessing a point.
3. **Do:** optionally generate a DTW draft first as a starting aid:
   ```
   uv run roobotto annotate propagate recordings/<song>/T1 recordings/<song>/<take> --out recordings/<song>/<take>/draft.json
   uv run roobotto annotate export recordings/<song>/<take>/draft.json --format audacity --out local/<song>-<take>-draft.txt
   ```
   Then import that `.txt` in Audacity and manually inspect and correct every boundary.
   **Expect:** `draft.json` stays `draft=True, verified=False`.
   **If not:** stop and hand the error output to the agent.
4. **Do:** export the corrected label track to `local/<song>-<take>-labels.txt` (Audacity TSV) or
   `.csv` (Sonic Visualiser). Stop the timer and `RECORD → annotation_minutes`.
   **Expect:** non-empty TSV/CSV file.
   **If not:** re-export using File > Export > Export Labels.
5. **Do:** import and validate into `annotations.json`:
   ```
   uv run roobotto annotate import local/<song>-<take>-labels.txt \
     --song local/songs/<song>.yaml \
     --take <song>/<take> \
     --sample-rate 48000 \
     --duration <duration_s> \
     --minutes <annotation_minutes> \
     --out recordings/<song>/<take>/annotations.json
   uv run roobotto annotate validate recordings/<song>/<take>/annotations.json --song local/songs/<song>.yaml
   ```
   **Expect:** prints `OK: <song>/<take> (...)`.
   **If not:** fix every printed validation issue in the label file and re-run.
6. **Do:** after personally checking every boundary against the audio, record verification:
   ```
   uv run roobotto annotate verify recordings/<song>/<take>/annotations.json --by randy
   uv run roobotto annotate validate recordings/<song>/<take>/annotations.json --song local/songs/<song>.yaml --eval
   ```
   **Expect:** `verified=True` and `--eval` exits 0.
   **If not:** pass `--boundary section#visit` only for the boundaries you checked.

## 6. Data capture
- Save human-verified `annotations.json` in `recordings/<song>/<take>/annotations.json` (and
  copy non-private manifest + annotations to `corpus/<song>/<take>/` when ready to commit).
- Keep label track files under `local/`.

| Field | Value |
|---|---|
| take | |
| label tool used (Audacity / Sonic Visualiser) | |
| annotation_minutes | |
| number of visits verified | |
| ambiguous intervals noted | |
| second annotator (if any) | |

## 7. Restore and teardown
Close Audacity/Sonic Visualiser. No hardware state was changed.

## 8. Sign-off
| Item | Value |
|---|---|
| Executed by / date | |
| All steps completed? (list skipped steps and why) | |
| Pass / fail against the acceptance check | |
| Anomalies or surprises | |
| Bench log path | |

## 9. Hand-back to the agent
Give the agent the filled-in table above (especially `annotation_minutes` for R12) and the path
to the verified `annotations.json` (no audio). The agent updates the pilot report, R12 effort
estimate, and `docs/evidence-register.md`.
