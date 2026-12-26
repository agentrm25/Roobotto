# TO-M-2 — MVP scene-change latency measurement (n ≥ 100)

| Field | Value |
|---|---|
| Serves | [T-06 Device tools](../implementation-plan.md#appendix-b--phase-0-task-cards), M-2 (day-14 item 7) |
| Revision | 1 (2026-12-25) |
| Estimated time | 30 minutes, plus 15 minutes setup |
| People needed | Randy only |
| Location | Bench (Mac + 4Cast MVP isolated or on verified H4 route) |

## 1. Purpose
Measure the end-to-end latency distribution (n ≥ 100) for a `bench_verified` 4Cast MVP scene
command using a calibrated timing reference on the same Mac clock, keeping fixture response
separate. Satisfies day-14 item 7.

## 2. Safety
- **CAUTION** `measure-latency` refuses any command not marked `bench_verified` with a bench log
  under `captures/`. Never bypass first-time verification (plan Section 10.2).
- **CAUTION** Confirm lights are safe and pointed away from eyes before sending 100 scene changes.
- **NOTE** Keep audio muted or low; no guitar/vocal audio passes through Roobotto.
- **NOTE** Back out at any time with Ctrl-C (or switch H4 to preset A if routed through the rig).

## 3. Prerequisites
- **Equipment:** Mac, 4Cast MVP, verified MIDI path (R-2), optional Ethernet link if observing
  Art-Net UDP 6454, or light sensor/240 fps camera.
- **Software:** Roobotto on `main` after T-06 PR merges; `local/rig.yaml` with `mvp.scene` marked
  `bench_verified`; `local/ports.yaml` populated.
- **Prior TOs:** TO-T-06 executed; R-2, H-5, M-1, and L-1 passed and logged in
  `docs/hardware-verification.md`.
- **Backups:** None required; MVP cues are read-only triggers.

## 4. Initial state
- MVP powered and loaded with a safe test show containing two distinct scenes (e.g. `chorus` and
  `solo_build`).
- If using Art-Net observer: confirm the MVP broadcasts Art-Net packets visible on the Mac
  network interface.

## 5. Procedure
1. **Do:** verify the observer sees changed Art-Net frames while you trigger the MVP manually from
   an external controller (KeyLab or SendMIDI):
   ```
   uv run roobotto artnet-observe --duration 15
   ```
   **Expect:** `U<n> seq=... changed=[...]` lines when the scene changes.
   **If not:** switch to the light-sensor or 240 fps video method and record its calibration error.
2. **Do:** run the 100-trial latency capture (explicitly armed for this run only):
   ```
   uv run roobotto measure-latency \
     --rig local/rig.yaml \
     --ports local/ports.yaml \
     --command mvp.scene \
     --value chorus \
     --alternate solo_build \
     --count 100 \
     --interval-ms 300 \
     --detector artnet \
     --reference "Art-Net UDP 6454 on Mac monotonic clock" \
     --calibration-error-ms <measured_ref_error_ms> \
     --fixture-response-ms <separate_fixture_ms> \
     --arm \
     --out captures/<date>-mvp/m2-latency.json
   ```
   **Expect:** `detected 100/100 (missed 0)` plus `min / median / p95 / p99 / max`.
   **If not:** record missed count and error message, inspect `artnet-observe` output, and stop.
3. **Do:** `RECORD → median_ms, p95_ms, p99_ms, missed, calibration_error_ms, fixture_response_ms`.

## 6. Data capture
Save `captures/<date>-mvp/m2-latency.json` (never commit `captures/`).

| Field | Value |
|---|---|
| date | |
| reference method | |
| calibration_error_ms | |
| fixture_response_ms | |
| detected / requested | |
| median_ms | |
| p95_ms | |
| p99_ms | |
| max_ms | |

## 7. Restore and teardown
No rig config persists arming. Disconnect bench cables or return H4 to preset A.

## 8. Sign-off
| Item | Value |
|---|---|
| Executed by / date | |
| All steps completed? (list skipped steps and why) | |
| Pass / fail against the acceptance check | |
| Anomalies or surprises | |
| Bench log path | |

## 9. Hand-back to the agent
Share the filled-in summary table and the JSON metrics (no audio). The agent updates
`docs/hardware-verification.md`, `docs/evidence-register.md`, and `mvp.scene.latency_ms` in
`local/rig.yaml` (or recommends the value to set).
