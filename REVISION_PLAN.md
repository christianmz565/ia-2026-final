# Revision Plan & GPU Execution Runbook

This document maps every comment from **Review 1** and **Review 2** to concrete pipeline, analysis, and manuscript changes, and provides the exact execution runbook for running the revised **Tier 3** benchmark on the RTX 5070 Ti GPU host.

---

## 1. Key Audit Findings Driving This Revision

Before modifying code, we audited the raw dataset, September run logs (`partials/rerun_logs/fullrun.log`), `last_run/`, and `uv.lock`:

1. **Board-level data leakage confirmed (Review 2 #2):**
   - The 4-digit filename prefix (`stem[:-5]`) identifies **81 physical timber boards** (5–74 sequential line-scan frames each). Consecutive frames (`100000000.jpg` in test, `100000001.jpg` in train) show the exact same board with a marrow streak crossing the frame boundary.
   - In the previous image-level split (`partials/s1_prepare_meta/split`), **81/81 boards** appeared in both `train` and `test`, and **334/400 (83.5%)** test frames had an adjacent `seq ± 1` frame in `train`.
   - Every defect class appears across **26–81 distinct boards**, making a zero-overlap board-grouped split cleanly feasible.
2. **Threshold-truncated COCO mAP & uncalibrated Cascade R-CNN (Review 1 #1, Review 2 #1):**
   - Saved predictions in `last_run/s4_evaluate_new` were filtered at `0.50` (Cascade R-CNN), `0.20` (RF-DETR), and `0.30` (YOLO26) *before* `COCOeval`, truncating PR curves asymmetrically.
   - RF-DETR's unthresholded test evaluation scored `0.725–0.774` mAP@0.5 (vs. `0.676–0.717` at `0.20`), and YOLO26's unthresholded validation mAP@0.5 ranked `BoxAug Std > BoxAug LibCom > Baseline` (opposite its `0.30`-truncated test ranking).
3. **Cold-start latency bug (Review 1 #6.2):**
   - `src/s4_evaluate/inference.py` started `time.perf_counter()` before model loading with no GPU warmup or `torch.cuda.synchronize()`, causing `baseline` (run first) to absorb `+3.2` to `+5.0` ms/image on every architecture.
4. **Confounded & misdescribed `BoxAug LibCom` arm (Review 1 #4.3, Review 2 #3):**
   - SHA-256 verification of the logged `s2_augments` config fingerprint (`f7db81ff41aea533`) proved the September run executed `blending_mode="poisson"` (classical Poisson seamless cloning), **not** neural harmonization (PCT-Net / BargainNet), while also dropping Lee et al.'s noise/morphology perturbations.
5. **Other verified discrepancies:**
   - **388 / 4,000** raw images (`9.7%`) are defect-free clean boards (not zero).
   - `albumentations_balanced` expanded train from `2,591` to `5,416` images (`2.09×` optimizer steps/epoch).
   - `uv.lock` pins `ultralytics==8.4.104` (manuscript stated `8.2.0`), and `mmdet==3.2.0` runs with `mmcv==2.2.0+pt2.7.0cu128` via an explicit runtime `__version__` guard override.
   - `paper/figures_exported/export_figures.py` hardcoded stale Fig. 1 percentages and swapped `Crack` / `Knot with Crack`; Section 4 had `"AP@0.75"` instead of `"AP@0.5:0.95"`, `"Knot_missing"` instead of `"Missing Knot"`, and wrong citation `[33]` (`kubat2000addressing` instead of Sechidis et al. 2011).

---

## 2. Experimental Design (Tier 3 Clean 3 × 4 Matrix)

- **Zero-leakage board-grouped 70/15/15 split:** 81 boards partitioned strictly at board granularity (~57 train / 12 valid / 12 test boards; zero shared boards, zero cross-split adjacent frames). Doubles/triples rare-class test supports (~20–37 instances per rare class vs. 12–21 previously), gives 12 independent test boards for board-cluster bootstrap, and reduces per-epoch training time ~12%.
- **Effective-number class weights:** Computed strictly from `split/train` (`partials/s1_prepare/split/class_weights.json`), never touching validation or test annotations.
- **Controlled 4-arm augmentation matrix (eliminating the two-variable BoxAug confound):**
  1. `baseline`: Framework-default online augmentations only (explicitly disclosed per detector).
  2. `albumentations_balanced`: Global photometric + geometric oversampling targeting 1:3 minority-to-majority ratio, with **step-matched epoch scaling** so total realized optimizer steps match `baseline` (eliminates the `2.09×` update confound and halves Albumentations GPU time).
  3. `boxaug_naive`: Deterministic shared paste plan (`scale 0.8–1.2`, `h/v flip`, class spatial priors, overlap check) with **direct pixel pasting**.
  4. `boxaug_pctnet`: **Byte-identical crops, geometric transforms, and paste coordinates** from the exact same shared paste plan, substituting **true neural harmonization via LibCom `ImageHarmonizationModel(model_type="PCTNet")`** (Guerreiro et al., CVPR 2023), with fail-fast execution (zero silent fallback to Poisson).
- **3 paired random seeds (`42, 43, 44`)** across all 12 configurations (**36 runs total**) with converged schedules:
  - **RF-DETR-m:** max `50` epochs, `patience=12`, `gradient_checkpointing=False` (~0.25 h/run).
  - **Cascade R-CNN (ResNet-50 + FPN):** canonical 2x schedule (`24` epochs, milestones `[16, 22]`), `patience=8`, `num_workers=6` (~0.50 h/run).
  - **YOLO26m:** canonical `100` epochs, `patience=25`, `cache="ram"`, `workers=6` (~0.42 h/run).
  - **Estimated total GPU wall-clock on RTX 5070 Ti:** **~14–15 hours** (fully cached per `(model, aug, seed)` tuple and resumable).
- **Permissive-floor COCO evaluation & separated operating-point calibration:**
  - All 36 checkpoints evaluated on `valid` and `test` at **`conf = 0.001`** (`maxDets = [1, 10, 100]`) through a single shared `pycocotools` `COCOeval` (mAP@0.5, mAP@0.5:0.95, `AP_S/M/L`, per-class AP).
  - Score-floor stability audited at `0.001`, `0.01`, and `0.05`.
  - Validation max-F1 calibration run for **all three architectures including Cascade R-CNN**, reporting both per-arm and family-baseline transferred thresholds, applied *only* to operating-point P/R/F1 and clean-board false-alarm rates.
- **Dedicated GPU latency & complexity profiling:**
  - `src/s4_evaluate/latency.py`: model pre-loaded, 50 warmup iterations, `torch.cuda.Event` + `torch.cuda.synchronize()` over all test images (batch=1), separating forward+postprocess from CPU I/O decode; reports mean ± std, p50, p95 ms/image, and FPS.
  - `src/s4_evaluate/complexity.py`: exact parameter counts (M), checkpoint size (MB), and GFLOPs at `960 × 384`.
- **Statistical uncertainty & signal analysis:**
  - `src/s5_analysis/uncertainty.py`: separates run-to-run variability (`mean ± std` across seeds 42–44) from test-sample uncertainty (**paired board-cluster bootstrap**, `B = 2,000` resamples, plus image-level bootstrap sensitivity and Holm-Bonferroni paired permutation p-values) with raw supports (`n_boxes`, `n_images`, `n_boards`).
  - `src/s5_analysis/signal_analysis.py`: quantitative foreground-vs-background contrast (RMS luminance contrast, CIE Lab $\Delta E$) and area/scale statistics per defect class.

---

## 3. Reviewer Comment Traceability Matrix

| ID | Reviewer Comment | Resolution (Code / Analysis / Paper) | Status |
|---|---|---|---|
| **R1-M1 / R2-M1** | Asymmetric thresholded mAP; Cascade uncalibrated; floor stability; threshold policy | `s4_evaluate/inference.py` (`conf=0.001`, `max_per_img=100`, Cascade `score_thr=0.001`), `calibrate.py` (all 3 models on `valid`, per-arm + baseline-transfer), `metrics.py` (shared `COCOeval` + `[0.001, 0.01, 0.05]` floor audit) | Code ready; run on GPU |
| **R1-M2 / R2-M4** | Single runs; rare supports (12–21); box-level Wilson CIs; paired uncertainty | 70/15/15 split increases rare supports ~2–3×; `s3_train` 3 seeds (`42–44`); `s5_analysis/uncertainty.py` paired board-cluster & image-level bootstrap CIs + Holm-Bonferroni permutation tests + raw supports | Code ready; run on GPU |
| **R1-M3 / R2-M3** | Confounded configs; non-convergence; optimizer steps; Params & FLOPs; checkpoint rules | Converged budgets (Cascade 24 ep, YOLO26 100 ep, RF-DETR 50 ep); step-matched `albumentations_balanced`; realized steps & selection rules logged in `summary_report.json`; `complexity.py` Params/GFLOPs; honest scope framing (representative configurations) | Code ready; run on GPU |
| **R1-M4 / R2-M3** | Framework-default augs undisclosed; train sizes/counts missing; LibCom 2-variable confound; augmented samples | Full framework-default online aug table in Section 3.4; `boxaug_common.py` shared paste plan isolates naive paste vs. true PCT-Net (`boxaug_pctnet`, zero fallback); `augmentation_stats.json` per-class counts; `augmented_samples_grid.png` | Code ready; run on GPU |
| **R1-M5 / R2-M3** | Unsupported attention "outlier token" & "spatial SNR" claims | `signal_analysis.py` computes Lab $\Delta E$, RMS contrast, and bbox scale vs. `AP_S/M/L`; attention explanation explicitly reframed as a mechanistic hypothesis in Section 5 | Code + prose updated |
| **R1-M6** | Contradictory RF-DETR audit recommendation; unclear latency varying across arms | `latency.py` with 50 warmup + `torch.cuda.Event`; Section 6 recommendations aligned strictly to calibrated precision/F1 vs. threshold-free ranking mAP & clean-board FP rates | Code + prose updated |
| **R1-M7** | Software version inconsistencies (`ultralytics 8.2.0`, `mmdet 3.2.0` + `mmcv 2.2.0`) | Section 3.2 updated to exact `uv.lock` versions (`ultralytics==8.4.104`, `mmcv==2.2.0+pt2.7.0cu128` custom wheel with documented runtime guard override) | Fixed in `paper.tex` |
| **R1-M8** | Positioning, missing long-tail detection lit (RFS, EQL/EQLv2, Seesaw, BAGS), "severe" 35:1 overstated | Title/prose softened to "Long-Tail Class Imbalance (35.3:1)" vs. 100:1–1000:1 benchmarks; Related Work & Theoretical Foundations cite RFS, EQL, EQLv2, Seesaw, BAGS; transparent benchmark positioning | Fixed in `paper.tex` & `references.bib` |
| **R2-M2** | Board/acquisition overlap, split manifests, near-duplicates, clean-board scope | `s1_prepare/split.py` board-grouped 70/15/15 split + `manifests/split_manifest.csv`; `s1_prepare/audit.py` MD5 + dHash + board-overlap audit; clean-board FP metrics + explicit population scope in Sections 3.3 & 6 | Code + prose updated |
| **R1-m1** | Fig. 1 percentages mismatch text | `export_figures.py` reads directly from `explore_stats.json` (no hardcoded values; fixes Crack / Knot-with-Crack swap) | Fixed in `export_figures.py` |
| **R1-m2 / R2-Add** | Section 4 `"AP@0.75"` typo (should be `AP@0.5:0.95`) | Fixed in `paper.tex` Section 4 to match Figure 8 | Fixed in `paper.tex` |
| **R1-m3** | Wrong citation `[33]` (`kubat2000addressing`) for iterative stratification | Replaced with Sechidis, Tsoumakas, & Vlahavas (2011), ECML PKDD (DOI verified) | Fixed in `paper.tex` & `references.bib` |
| **R1-m4** | YOLO26 lacks proper citation | Added Jocher et al. (2026), *Ultralytics YOLO26*, arXiv:2606.03748 | Fixed in `paper.tex` & `references.bib` |
| **R1-m5** | Fig. 13 plots incomparable losses across frameworks on one axis | Replaced with 1×3 per-paradigm faceted loss subplot with independent y-axes & explicit caption caveat | Fixed in `figures.py` & `paper.tex` |
| **R1-m6** | Class naming inconsistent (`Knot_missing` vs `Missing Knot`) | Standardized display names across `paper.tex`, tables, and figure scripts | Fixed in `paper.tex` |
| **R1-m7** | Introduction overly long on legacy methods | Condensed handcrafted & early-CNN paragraph in Section 1 | Fixed in `paper.tex` |

---

## 4. Next-Week GPU Execution Runbook (RTX 5070 Ti Host)

### Step 0: Sync Repo & Environment on GPU Host

```bash
git pull origin main
uv sync
# Verify GPU visibility and locked versions
nvidia-smi
uv run python -c "import torch, ultralytics, mmdet, rfdetr, libcom; print(torch.__version__, torch.cuda.is_available(), ultralytics.__version__, mmdet.__version__)"
```

*(Optional: before replacing `partials/`, back up any previous run directory if you want to keep the September checkpoints archived: `mv partials partials_sep2026_backup`.)*

### Step 1: 5-Minute End-to-End Smoke Test (Recommended Before Overnight Run)

Verify all 3 frameworks, PCT-Net weight download, `conf=0.001` eval, calibration, latency warmup, and analysis on a tiny 1-epoch, 1-seed check:

```bash
just revision-smoke
```

Confirm:
- `partials/s1_prepare/split/leakage_audit.json` shows `board_overlap_pairs == 0` and `cross_split_adjacent_frames == 0`.
- `partials/s2_augments/augmented/boxaug_pctnet/harmonization_manifest.json` shows `degraded_images == 0` and `model_type == "PCTNet"`.
- No OOM errors with `RF-DETR gradient_checkpointing=False` (expected ~9–11 GB / 16 GB VRAM; if tight, override `--s3_train rf_detr.gradient_checkpointing=true`).

### Step 2: Run Full Tier 3 Benchmark (~14–15 h, Resumable)

Launch inside `tmux` / `screen` so disconnects do not interrupt training:

```bash
# Clear smoke-test s3/s4/s5 outputs if you ran Step 1, keeping s1/s2 cached
rm -rf partials/s3_train partials/s4_evaluate partials/s5_analysis

# Execute full Tier 3 pipeline (s1 -> s2 -> s3 [36 runs] -> s4 -> s5)
just revision-tier3 2>&1 | tee partials/tier3_fullrun.log
```

Because every `(model, aug, seed)` step uses `run_cached_step`, re-running `just revision-tier3` automatically skips completed runs and resumes from the last incomplete configuration.

### Step 3: Verify Generated Artifacts

```bash
# Check all 36 training runs + evaluation + analysis outputs exist
uv run python -c "
import json
agg = json.load(open('partials/s5_analysis/aggregated.json'))
print('Per-seed rows:', len(agg['per_seed_rows']), '(expected 36)')
print('Summary rows:', len(agg['summary_rows']), '(expected 12)')
audit = json.load(open('partials/s1_prepare/split/leakage_audit.json'))
print('Board overlap:', audit['board_overlap'])
"
```

### Step 4: Copy Compact Results Back & Export Manuscript Figures/Tables

Copy only the lightweight JSON/CSV/figure artifacts (no multi-GB `.pth` weights needed) back to the writing machine:
- `manifests/split_manifest.csv`
- `partials/s1_prepare/explore_stats.json`
- `partials/s1_prepare/split/leakage_audit.json`
- `partials/s1_prepare/split/class_weights.json`
- `partials/s2_augments/augmentation_summary.json`
- `partials/s4_evaluate/model_complexity.json`
- `partials/s4_evaluate/latency_benchmark.json`
- `partials/s5_analysis/` (all JSON, CSV, and `figures/`)

Then regenerate 600 DPI figures/tables and populate the marked `TODO(TIER3)` numerical cells in `paper/latex/paper.tex`:

```bash
just figures-export
just tables-export
just paper-latex
```

---

## 5. Post-Run Manuscript Update Checklist

Once `just revision-tier3` finishes, update the sections marked `% TODO(TIER3)` in `paper/latex/paper.tex`:
- [ ] **Abstract:** Insert new 3-seed mean ± std `mAP@0.5` / `mAP@0.5:0.95` and calibrated `F1` / `Precision` from `partials/s5_analysis/aggregated.json`.
- [ ] **Section 3.3 & Table (Split & Augmentation Accounting):** Fill exact post-preprocess 70/15/15 board/image/box counts, near-duplicate audit numbers, per-arm augmented counts, and realized optimizer steps.
- [ ] **Table 2 (Hyperparameters & Complexity):** Fill measured Params (M), GFLOPs (`960×384`), and verified epochs/steps from `model_complexity.json`.
- [ ] **Table 3 (Main 3×4 Results):** Replace single-run values with 3-seed `mean ± std` (`mAP@0.5`, `mAP@0.5:0.95`, `AP_S/M/L`, calibrated `P/R/F1`, calibrated thresholds, clean-board FP rate, score-floor stability).
- [ ] **Table 4 (Paired Uncertainty & Per-Class Supports):** Insert paired board-cluster bootstrap 95% CIs, Holm-Bonferroni permutation p-values, and raw supports (`n_boxes`, `n_images`, `n_boards`) from `uncertainty_report.json`.
- [ ] **Section 4 & 5 Prose:** Update all narrative rankings, augmentation deltas ($\Delta\text{mAP}$), contrast/SNR Spearman correlations (`signal_analysis.json`), and warmed GPU latency numbers (`latency_benchmark.json`) to match the verified Tier 3 outcomes.
- [ ] **Section 6 (Conclusions & Deployment):** Verify every deployment recommendation strictly matches calibrated precision/F1 vs. ranking mAP and measured GPU latency.
- [ ] **Compile & Inspect:** Run `just figures-export && just tables-export && just paper-latex` and visually verify every figure and table in `paper/latex/paper.pdf`.
