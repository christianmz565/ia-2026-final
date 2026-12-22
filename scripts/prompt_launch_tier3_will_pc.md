# Prompt: Launch Tier 3 Training on `root@will-pc` (Two ~50/50 Sessions)

You are launching the revised Tier 3 wood-defect detection benchmark on the remote host `root@will-pc` from this local repository. The run is split cleanly into **two separate ~7–7.5 hour sessions** (Part 1 and Part 2) at completed `(model, aug, seed)` boundaries so neither session is ever interrupted mid-run. Your goal is to explore the remote host first, sync only the updated setup cleanly, prepare both resilient detached runner scripts (surviving SSH disconnects and this local PC powering off), launch **Part 1** now, wait until initialization finishes, and verify active GPU training has started before exiting. *(Later, when ready for Part 2, follow Step 6 without erasing `partials/`.)*

### Rules & Safety
- Do NOT rely on `git pull` on `will-pc`. Use `rsync`.
- Because disk space on `will-pc` is limited, do NOT back up old `partials/` into a duplicate copy. Delete obsolete/incompatible `partials/` subdirectories and `manifests/` in place while preserving reusable inputs (`partials/s1_prepare/raw/`, `partials/s1_prepare/processed/`, `partials/s1_prepare/explore_stats.json`, plus root-level `rf-detr-medium.pth`, `yolo26m.pt`, and `deps/libcom` so we don't re-transfer or re-download multi-GB files).
- Do NOT copy this local host's `.venv/` or multi-GB `partials/s1_prepare/{processed,split}` / `last_run/` / `.git/` over the remote host.
- Fail fast: do not tolerate silent fallbacks (especially in `boxaug_pctnet`, which must use true PCT-Net neural harmonization).

### Step 1 — Explore `root@will-pc` first
Connect via SSH to `root@will-pc` and inspect:
1. Where the project directory currently lives (check `/root`, `/home`, `/data`, `/srv`, etc.) and any existing `partials/` (`du -sh partials/* partials/*/* 2>/dev/null`), `last_run/`, `manifests/`, `deps/libcom`, `rf-detr-medium.pth`, `yolo26m.pt`, `partials/s1_prepare/raw` (verify raw has 4,000 images + 4,000 labels / ~3.2 GB), and `partials/s1_prepare/processed` (~639 MB, reusable if complete since preprocessing code/constants are unchanged).
2. Existing Python / `uv` / Nix tooling: `which uv just tmux systemd-inhibit`, whether `.venv/` exists and what versions are installed (`torch`, `cuda`, `ultralytics`, `mmdet`, `mmcv`, `rfdetr`, `libcom`), and where the `uv` cache / LibCom pretrained weights live.
3. Hardware & disk: `nvidia-smi`, `df -h` (with post-training non-best checkpoint pruning enabled in `src/s3_train/`, expect **~12–15 GB total** for the full Tier 3 workspace: ~6.4 GB datasets + ~0.43 GB pretrained weights + ~5.2–8.3 GB best-only checkpoints across 36 runs + ~0.1–0.3 GB eval/analysis JSONs & figures, plus ~1–2 GB temporary headroom while a training epoch is active; verify enough free space remains **after** Step 3 deletes old `partials/`), `free -h`, `nproc`.
4. Sleep/session behavior: `systemctl status sleep.target suspend.target hibernate.target`, and check `/etc/systemd/logind.conf` (`KillUserProcesses`) and `tmux` availability so closing SSH or powering off this PC will not terminate or suspend `will-pc`.
5. Also note whether any old training process is still running.

### Step 2 — Sync updated project files cleanly with `rsync`
From this local machine, rsync the updated repository code and config to the discovered project directory on `root@will-pc` using `rsync -azv` with explicit excludes so we preserve remote `.venv/`, `partials/`, caches, and pretrained weights:
- Include: `src/`, `tests/`, `Justfile`, `pyproject.toml`, `uv.lock`, `.python-version`, `REVISION_PLAN.md`, `paper/figures_exported/export_figures.py` (and `deps/libcom` ONLY if missing on `will-pc`; `partials/s1_prepare/raw` ONLY if missing/incomplete on `will-pc`; `rf-detr-medium.pth` / `yolo26m.pt` ONLY if missing on `will-pc`).
- Exclude: `.venv/`, `.git/`, `.direnv/`, `.ruff_cache/`, `.pytest_cache/`, `.mypy_cache/`, `__pycache__/`, `*.pyc`, `partials/`, `last_run/`, `results/`, `deliverables/`, `manifests/`, `.playwright-mcp/`.
- Note: Do NOT pass `--delete` unless scoped strictly to `src/` and `tests/` (we want old `src/s5_analysis/bonferroni_intervals.py` gone so it doesn't linger, while leaving remote `partials/` and weights untouched).

### Step 3 — Prepare environment & clean stage directories on `will-pc`
1. Clean obsolete `partials/` entries **in place** (do NOT duplicate them into a backup folder) while preserving only reusable data:
   - **Keep:**
     - `partials/s1_prepare/raw/` (~3.2 GB — identical Kaggle dataset; verify 4,000 images + 4,000 labels)
     - `partials/s1_prepare/processed/` (~639 MB — keep if intact, since `src/s1_prepare/preprocess.py` and its constants are unchanged; `s1_preprocess` will log `step_cached` and skip re-cropping)
     - `partials/s1_prepare/explore_stats.json` (4 KB — keep only alongside `processed/`)
   - **Erase:** everything else inside `partials/` and `manifests/`, which are stale/incompatible with Tier 3 (`s1_prepare/split/` changed to board-grouped 70/15/15, `s2_augments/` uses the new split + `boxaug_naive`/`boxaug_pctnet`, `s3_train/` retrains all 36 runs, plus `s4_evaluate*`, `s4_calib`, `s5_analysis*`, `*_meta`, `rerun_logs`, old zips/logs, and `manifests/`).
   - Run from `<REMOTE_PROJECT_DIR>` after verifying `pwd` and printing `df -h` before and after:
     ```bash
     df -h .
     # Keep only raw/ (and processed/ + explore_stats.json if intact)
     rm -rf \
       partials/s1_prepare/split \
       partials/s2_augments \
       partials/s3_train \
       partials/s4_evaluate \
       partials/s4_evaluate_new \
       partials/s4_calib \
       partials/s5_analysis \
       partials/s5_analysis_new \
       partials/s1_prepare_meta \
       partials/s3_train_meta \
       partials/rerun_logs \
       partials/ia-final.zip \
       partials/tier3_fullrun.log \
       manifests
     # Inspect any remaining entries under partials/ and delete any other stale dirs/files
     # (except s1_prepare/raw, s1_prepare/processed, s1_prepare/explore_stats.json).
     ls -la partials partials/s1_prepare
     df -h .
     ```
   - If `partials_legacy_backup/` exists from a prior run, or if disk is still tight after cleaning `partials/` (e.g. `< 20 GB` free), check `du -sh` of `last_run/` and caches (`uv cache`, `~/.cache`) and clean only safe/redundant items. If `partials/s1_prepare/processed/` was missing or incomplete, also delete `partials/s1_prepare/explore_stats.json` so both regenerate cleanly.
2. Sync Python environment with `uv sync` (reusing the remote `uv` cache / `.venv` whenever compatible; check whether `flake.nix`/Nix shell is used on `will-pc` and activate it if needed).
3. Verify locked GPU stack & imports:
   ```bash
   nvidia-smi
   uv run python -c "import torch, ultralytics, mmdet, rfdetr; from libcom.image_harmonization import ImageHarmonizationModel; print('torch', torch.__version__, 'cuda', torch.cuda.is_available(), 'ultra', ultralytics.__version__, 'mmdet', mmdet.__version__)"
   ```
4. Quickly verify CPU unit tests on the remote host:
   ```bash
   uv run pytest -v tests/test_revision_pipeline.py
   ```
   Confirm zero failures before burning GPU hours.

### Step 4 — Prepare & launch Part 1 in a detached, suspend-inhibited `tmux` session
To make the run completely resilient to SSH disconnects, network drops, and this local PC powering off:
1. Double-check `systemd-inhibit --list`, `systemctl status sleep.target suspend.target hibernate.target`, and `/etc/systemd/logind.conf` (`KillUserProcesses` must not kill detached processes on logout; if `KillUserProcesses=yes`, run `loginctl enable-linger root` or confirm `tmux` survives SSH exit).
2. Create two reusable runner scripts inside `partials/` (avoiding nested-quote bugs in `tmux`, keeping unbuffered logs in `partials/tier3_fullrun.log`, and writing an explicit exit status marker so you can verify completion cleanly after reconnecting):
   - **`partials/run_tier3_part1.sh` (~7.4 h: `s1_prepare`, `s2_augments`, and 20 training runs — full `seed_42` 3×4 matrix + `seed_43` `rf_detr,yolo26`):**
     ```bash
     cat <<'EOF' > partials/run_tier3_part1.sh
     #!/usr/bin/env bash
     set -euo pipefail
     export PYTHONUNBUFFERED=1
     LOG="partials/tier3_fullrun.log"
     STATUS="partials/tier3_part1.status"
     echo "RUNNING $(date -Is)" > "$STATUS"
     trap 'rc=$?; echo "EXIT=$rc $(date -Is)" > "$STATUS"; echo "=== END PART 1 (EXIT=$rc) $(date -Is) ===" | tee -a "$LOG"' EXIT
     {
       echo "=== START PART 1 $(date -Is) ==="
       uv run python -m src --only s1_prepare s2_augments
       uv run python -m src --only s3_train --s3_train seeds=42
       uv run python -m src --only s3_train --s3_train seeds=43 models=rf_detr,yolo26
       echo "=== DONE PART 1 $(date -Is) ==="
     } 2>&1 | tee -a "$LOG"
     EOF
     chmod +x partials/run_tier3_part1.sh
     ```
   - **`partials/run_tier3_part2.sh` (~7.2 h: remaining 16 training runs + `s4_evaluate` + `s5_analysis`):**
     ```bash
     cat <<'EOF' > partials/run_tier3_part2.sh
     #!/usr/bin/env bash
     set -euo pipefail
     export PYTHONUNBUFFERED=1
     LOG="partials/tier3_fullrun.log"
     STATUS="partials/tier3_part2.status"
     echo "RUNNING $(date -Is)" > "$STATUS"
     trap 'rc=$?; echo "EXIT=$rc $(date -Is)" > "$STATUS"; echo "=== END PART 2 (EXIT=$rc) $(date -Is) ===" | tee -a "$LOG"' EXIT
     {
       echo "=== START PART 2 $(date -Is) ==="
       uv run python -m src --only s3_train --s3_train seeds=43 models=cascade_rcnn
       uv run python -m src --only s3_train --s3_train seeds=44
       uv run python -m src --only s4_evaluate s5_analysis
       echo "=== DONE $(date -Is) ==="
     } 2>&1 | tee -a "$LOG"
     EOF
     chmod +x partials/run_tier3_part2.sh
     ```
   *(If `will-pc` requires a Nix dev shell, wrap the `uv run ...` lines with `nix develop -c ...`. If `systemd-inhibit` is unavailable or fails inside that context, explain why and configure the safest non-destructive alternative, e.g., `tmux` + verifying sleep targets are masked/inactive.)*
   *(Do **NOT** interrupt a running session with `timeout` or Ctrl-C; if a session ever stops unexpectedly, simply re-running the same script automatically skips completed `(model, aug, seed)` runs via `summary_report.json` caching.)*
3. Launch **Part 1** inside a detached `tmux` session (`tier3-part1`) wrapped in `systemd-inhibit`:
   ```bash
   tmux new-session -d -s tier3-part1 "cd '<REMOTE_PROJECT_DIR>' && systemd-inhibit --what=sleep:idle:handle-lid-switch:handle-suspend-key --who='tier3-benchmark-p1' --why='Running Tier 3 Part 1 (s1+s2+20 runs)' bash partials/run_tier3_part1.sh"
   ```
   *(If you are only preparing Part 1 now, do NOT launch Part 2 yet.)*
4. Verify disconnect resilience before trusting the session:
   - Confirm `tmux has-session -t tier3-part1` succeeds.
   - Confirm `systemd-inhibit --list` shows the active `tier3-benchmark-p1` lock.
   - Test/verify `partials/tier3_part1.status` reads `RUNNING ...` and `partials/tier3_fullrun.log` is actively receiving output.
   - Remember: SSH can now be closed and this local PC can be powered off safely — all processes run inside the remote `tmux` server under `systemd-inhibit` and log directly to disk.

### Step 5 — Wait for initialization & verify active GPU training
Do NOT disconnect immediately after launching. Poll periodically (every 30–60 s) until `s1_prepare`, `s2_augments`, and the start of `s3_train` complete cleanly, then verify all of the following:
1. **`s1_prepare` passed zero-leakage audit:**
   - Check `partials/s1_prepare/split/leakage_audit.json`: verify `total_board_overlap == 0` and `test_frames_with_adjacent_train_frame == 0`.
   - Confirm `manifests/split_manifest.csv` and `partials/s1_prepare/split/class_weights.json` exist.
2. **`s2_augments` completed cleanly with true PCT-Net:**
   - Check `partials/s2_augments/augmentation_summary.json` and `partials/s2_augments/boxaug_paste_plan.json` exist.
   - Check `partials/s2_augments/augmented/boxaug_pctnet/harmonization_manifest.json`: confirm `model_type == "PCTNet"` and `degraded_images == 0` (no silent fallback).
   - Confirm `aug_pctnet` and `aug_naive` report matching `added_instances` / paste plan operations.
3. **`s3_train` active training verified:**
   - Confirm `partials/tier3_fullrun.log` shows the first `(model, aug, seed)` training run actively progressing (dataloader started, loss/step or epoch progress updating, no tracebacks or OOMs).
   - Run `nvidia-smi` and confirm the Python training process is actively using the GPU (nonzero GPU utilization and VRAM allocated).
   - Confirm `tmux has-session -t tier3-part1` succeeds and `systemd-inhibit --list` still holds the `tier3-benchmark-p1` sleep lock.
   - Check `df -h .` and note current disk usage.
4. Once verified, leave the `tier3-part1` `tmux` session running untouched (safe to close SSH and power off this local host) and return a concise summary with:
   - Remote project path, which old `partials/` entries were kept vs. erased, and disk free before/after (`df -h`)
   - What was reused vs. synced/installed
   - `leakage_audit.json` key counts & `harmonization_manifest.json` verification
   - Currently active model/aug/seed, GPU VRAM/util from `nvidia-smi`, and estimated completion window for Part 1 (~7.4 h)
   - Exact commands to check status/re-attach later (`ssh root@will-pc 'cat <REMOTE_PROJECT_DIR>/partials/tier3_part1.status && tail -n 30 <REMOTE_PROJECT_DIR>/partials/tier3_fullrun.log'` or `ssh root@will-pc -t 'tmux attach -t tier3-part1'`).

### Step 6 — Later: Verify Part 1 & Launch Part 2 (~7.2 h)
When you return for the second session (do **NOT** erase `partials/` — keep all Part 1 outputs!):
1. Verify Part 1 completed cleanly and the GPU is idle:
   - `cat partials/tier3_part1.status` shows `EXIT=0 ...` and `partials/tier3_fullrun.log` contains `=== DONE PART 1 ... ===`.
   - `tmux has-session -t tier3-part1` is gone (or exited) and `nvidia-smi` shows no lingering training PID.
   - Count completed runs: `find partials/s3_train -name summary_report.json | wc -l` equals **20** (full `seed_42` 3×4 matrix + `seed_43` `rf_detr` & `yolo26`).
   - Quick sanity check on `partials/s3_train/*/baseline/seed_42/summary_report.json` (metrics, early stopping, realized wall-clock times) and `df -h .` / `du -sh partials/*`.
2. Launch **Part 2** in a fresh detached, suspend-inhibited `tmux` session (`tier3-part2`):
   ```bash
   tmux new-session -d -s tier3-part2 "cd '<REMOTE_PROJECT_DIR>' && systemd-inhibit --what=sleep:idle:handle-lid-switch:handle-suspend-key --who='tier3-benchmark-p2' --why='Running Tier 3 Part 2 (16 runs+s4+s5)' bash partials/run_tier3_part2.sh"
   ```
   *(If disk space is extremely tight before Part 2, check free space first: expect another ~3–6 GB of best-only checkpoints across the remaining 16 runs.)*
3. Confirm `tmux has-session -t tier3-part2`, `systemd-inhibit --list` shows `tier3-benchmark-p2`, `partials/tier3_part2.status` reads `RUNNING ...`, and `nvidia-smi` shows active GPU training for `cascade_rcnn` `seed_43` before closing SSH / powering off this local host.
4. Once `partials/tier3_part2.status` shows `EXIT=0 ...` and `partials/tier3_fullrun.log` ends with `=== DONE ... ===` (36 `summary_report.json` files + `s4_evaluate` + `s5_analysis`), proceed with `scripts/prompt_retrieve_tier3_will_pc.md`.
