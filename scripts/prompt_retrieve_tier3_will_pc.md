# Prompt: Retrieve Non-Replicable Tier 3 Results from `root@will-pc`

Retrieve the completed Tier 3 benchmark results from `root@will-pc` back into this local repository (`/home/cricro/store/projects/ia-2026-final`), transferring ONLY the compact artifacts that cannot be replicated on this CPU-only host (or that are needed to guarantee exact ID/result parity without copying multi-GB model weights, full augmented image trees, or raw datasets).

### Rules
- Verify the run actually finished cleanly before copying anything (do not pull half-written files).
- Do NOT download multi-GB training artifacts or replicable datasets:
  - EXCLUDE `*.pt`, `*.pth`, `*.safetensors`, `*.onnx`, `*.ckpt`, `checkpoints/`
  - EXCLUDE `partials/s1_prepare/raw/`, `partials/s1_prepare/processed/`, `partials/s1_prepare/split/*/images/`, `partials/s1_prepare/split/*/labels/`
  - EXCLUDE `partials/s2_augments/augmented/*/train/`, `partials/s2_augments/augmented/*/valid/`, `partials/s2_augments/augmented/*/test/`
  - EXCLUDE `.venv/`, `.git/`, caches
- Use `rsync -az` (compressed, preserving relative paths) so the transfer is fast and minimal.
- Do NOT overwrite existing local backups/history (`last_run/`, `partials/s1_prepare_meta/`, `partials/s3_train_meta/`, `partials/s4_evaluate_new/`, `partials/s5_analysis_new/`, `partials/s1_prepare/raw/`).

### Step 1 — Locate remote project & verify Tier 3 completion
SSH into `root@will-pc`, locate the project directory, and check:
1. Whether the `tier3` `tmux` session / training process has finished (`=== DONE ... ===` in `partials/tier3_fullrun.log`, no lingering training PID in `nvidia-smi`).
2. Completeness of all 36 runs and evaluation/analysis artifacts:
   - `partials/s5_analysis/aggregated.json` has `36` `per_seed_rows` and `12` `summary_rows`.
   - `partials/s1_prepare/split/leakage_audit.json` shows `total_board_overlap == 0` and `test_frames_with_adjacent_train_frame == 0`.
   - `partials/s2_augments/augmented/boxaug_pctnet/harmonization_manifest.json` shows `model_type == "PCTNet"` and `degraded_images == 0`.
   - `partials/s4_evaluate/latency_benchmark.json` and `partials/s4_evaluate/model_complexity.json` exist and cover all 3 models (`rf_detr`, `cascade_rcnn`, `yolo26`).
   - Count `summary_report.json` / `history.json` under `partials/s3_train/` (expect 36 each) and `predictions.json` / `predictions_val.json` / `calibration.json` / `metrics.json` / `results.json` under `partials/s4_evaluate/` (expect 36 each).
3. Inspect total transfer size before copying (`du -sh` of the exact files listed in Step 2).

### Step 2 — Retrieve only non-replicable & parity-critical artifacts
Transfer with `rsync -az --relative` from `<REMOTE_PROJECT_DIR>/./` into `/home/cricro/store/projects/ia-2026-final/`:
1. **Run provenance & split manifests (tiny, guarantees exact ID parity with predictions):**
   - `manifests/split_manifest.csv`
   - `partials/tier3_fullrun.log`
   - `partials/s1_prepare/explore_stats.json`
   - `partials/s1_prepare/split/split_manifest.csv`
   - `partials/s1_prepare/split/leakage_audit.json`
   - `partials/s1_prepare/split/class_weights.json`
   - `partials/s1_prepare/split/train/_annotations.coco.json`
   - `partials/s1_prepare/split/valid/_annotations.coco.json`
   - `partials/s1_prepare/split/test/_annotations.coco.json`
2. **GPU harmonization provenance & augmentation accounting (tiny JSONs; PCT-Net itself cannot run fast on CPU):**
   - `partials/s2_augments/augmentation_summary.json`
   - `partials/s2_augments/boxaug_paste_plan.json`
   - `partials/s2_augments/augmented/*/augmentation_stats.json`
   - `partials/s2_augments/augmented/boxaug_pctnet/harmonization_manifest.json`
3. **Training logs & realized optimizer provenance (cannot be replicated without GPU re-training):**
   - `partials/s3_train/*/*/seed_*/summary_report.json`
   - `partials/s3_train/*/*/seed_*/summary_report.md`
   - `partials/s3_train/*/*/seed_*/history.json`
4. **GPU evaluation predictions, calibration, warmed CUDA latency & FLOPs (irreplaceable GPU outputs; having `predictions.json` + `predictions_val.json` lets us recompute any metric, threshold sweep, floor audit, or bootstrap CI locally on CPU):**
   - `partials/s4_evaluate/latency_benchmark.json`
   - `partials/s4_evaluate/model_complexity.json`
   - `partials/s4_evaluate/*/*/seed_*/predictions.json`
   - `partials/s4_evaluate/*/*/seed_*/predictions_val.json`
   - `partials/s4_evaluate/*/*/seed_*/calibration.json`
   - `partials/s4_evaluate/*/*/seed_*/metrics.json`
   - `partials/s4_evaluate/*/*/seed_*/results.json`
5. **Final analysis outputs & rendered figures (especially `augmented_samples_grid.{png,svg}`, which depends on the remote `boxaug_pctnet` image directory we intentionally skipped):**
   - `partials/s5_analysis/` (all JSON, CSV, and `figures/`)

*(Note: If any `predictions*.json` files are unexpectedly huge, still include them unless the user instructs otherwise, because they are the only compact representation of the 36 trained models' outputs—just report their exact compressed vs. uncompressed size.)*

### Step 3 — Verify local integrity & report back
After `rsync` completes:
1. Verify locally with Python that:
   - `manifests/split_manifest.csv` exists and matches `partials/s1_prepare/split/split_manifest.csv`.
   - `partials/s5_analysis/aggregated.json` loads with 36 `per_seed_rows` and 12 `summary_rows`.
   - All 36 `summary_report.json`, `history.json`, `predictions.json`, `predictions_val.json`, `calibration.json`, `metrics.json`, and `results.json` files are present and non-empty.
   - Zero `.pt`/`.pth`/`.safetensors`/`.onnx` files were accidentally transferred under `partials/s3_train/` or `partials/s4_evaluate/`.
   - `partials/s1_prepare/split/leakage_audit.json` shows zero board/adjacent-frame leakage and `harmonization_manifest.json` shows `model_type == "PCTNet"` and `degraded_images == 0`.
2. Return a concise summary of:
   - Total bytes transferred and disk size added locally
   - Completeness check results (counts of all artifacts + leakage/PCT-Net status)
   - Any missing or unexpected files (or warn clearly if the remote run had failed/incomplete runs)
   - Remind that next steps are updating `% TODO(TIER3)` cells in `paper/latex/paper.tex` and running `just figures-export && just tables-export && just paper-latex` (using `REVISION_PLAN.md` Section 5).
