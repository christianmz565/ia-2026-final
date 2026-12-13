"""s4_evaluate pipeline — permissive-floor valid/test inference -> calibration -> metrics -> latency & complexity.

Standalone usage:
    uv run python -m src.s4_evaluate.pipeline [--models rf_detr,cascade_rcnn,yolo26] [--seeds 42,43,44]
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import structlog

from src.config import RFDETRConfig, S4Config
from src.constants import (
    CALIBRATION_FILENAME,
    COMPLEXITY_FILENAME,
    LATENCY_FILENAME,
    S3_OUTPUT,
    S4_OUTPUT,
    SPLIT_DATASET,
    TEST_SPLIT,
    VALID_SPLIT,
)
from src.s4_evaluate.calibrate import calibrate_threshold
from src.s4_evaluate.complexity import profile_all_models
from src.s4_evaluate.export import export_results
from src.s4_evaluate.inference import run_inference
from src.s4_evaluate.latency import benchmark_all_models
from src.s4_evaluate.metrics import compute_metrics

logger = structlog.get_logger(__name__)


def _order_augments_baseline_first(augments: list[str]) -> list[str]:
    """Ensure ``baseline`` runs first so family-baseline threshold sensitivity is always available."""
    if "baseline" in augments:
        return ["baseline"] + [a for a in augments if a != "baseline"]
    return list(augments)


def run_pipeline(config: S4Config | None = None) -> None:
    """Evaluate all trained (model, aug, seed) checkpoints on canonical val/test splits."""
    config = config or S4Config()
    if not config.seeds:
        raise ValueError("S4Config.seeds must contain at least one seed")

    val_dir = SPLIT_DATASET / VALID_SPLIT
    test_dir = SPLIT_DATASET / TEST_SPLIT
    val_gt = val_dir / "_annotations.coco.json"
    test_gt = test_dir / "_annotations.coco.json"
    for req_path in (val_gt, test_gt):
        if not req_path.exists():
            raise FileNotFoundError(f"Canonical split ground truth missing: {req_path}. Run s1_prepare first.")

    ordered_augments = _order_augments_baseline_first(config.augments)
    resolution = config.eval.resolution or RFDETRConfig().imgsz

    logger.info(
        "s4_pipeline_start",
        models=config.models,
        augments=ordered_augments,
        seeds=config.seeds,
        score_floor=config.eval.conf_threshold,
    )

    representative_model_dirs: dict[str, Path] = {}

    for seed in config.seeds:
        for model_name in config.models:
            baseline_threshold_for_seed: float | None = None

            for aug_name in ordered_augments:
                eval_out_dir = S4_OUTPUT / model_name / aug_name / f"seed_{seed}"
                eval_out_dir.mkdir(parents=True, exist_ok=True)

                model_dir = S3_OUTPUT / model_name / aug_name / f"seed_{seed}"
                if not model_dir.exists():
                    raise FileNotFoundError(
                        f"Training output missing for model={model_name!r}, aug={aug_name!r}, seed={seed} at {model_dir}"
                    )

                if model_name not in representative_model_dirs:
                    representative_model_dirs[model_name] = model_dir

                # 1. Permissive-floor validation inference + max-F1 calibration (all 3 models)
                val_pred_path = eval_out_dir / "predictions_val.json"
                run_inference(
                    model_path=model_dir,
                    data_dir=val_dir,
                    output_path=val_pred_path,
                    device=config.eval.device,
                    conf_threshold=config.eval.conf_threshold,
                    max_images=config.eval.max_images,
                    checkpoint=config.eval.checkpoint or None,
                    sample_seed=config.eval.sample_seed,
                    resolution=resolution,
                )
                calib = calibrate_threshold(
                    val_predictions=val_pred_path,
                    val_ground_truth=val_gt,
                    output_path=eval_out_dir / CALIBRATION_FILENAME,
                )
                arm_threshold = float(calib["best_threshold"])
                if aug_name == "baseline":
                    baseline_threshold_for_seed = arm_threshold

                active_threshold = (
                    arm_threshold
                    if config.eval.calibration_mode == "per_arm"
                    else (baseline_threshold_for_seed if baseline_threshold_for_seed is not None else arm_threshold)
                )

                # 2. Permissive-floor test inference (conf=0.001)
                test_pred_path = eval_out_dir / "predictions.json"
                pred_meta = run_inference(
                    model_path=model_dir,
                    data_dir=test_dir,
                    output_path=test_pred_path,
                    device=config.eval.device,
                    conf_threshold=config.eval.conf_threshold,
                    max_images=config.eval.max_images,
                    checkpoint=config.eval.checkpoint or None,
                    sample_seed=config.eval.sample_seed,
                    resolution=resolution,
                )

                # 3. Unified COCO AP + floor sensitivity + calibrated operating point + clean-board FP
                metrics_path = eval_out_dir / "metrics.json"
                metrics = compute_metrics(
                    predictions=test_pred_path,
                    ground_truth=test_gt,
                    operating_threshold=active_threshold,
                    baseline_threshold=baseline_threshold_for_seed,
                    score_floor=config.eval.conf_threshold,
                    output_path=metrics_path,
                )

                enriched: dict[str, Any] = dict(metrics)
                enriched["model"] = model_name
                enriched["augmentation"] = aug_name
                enriched["seed"] = int(seed)
                enriched["calibration_mode"] = config.eval.calibration_mode
                enriched["val_calibrated_threshold"] = arm_threshold
                enriched["val_calibrated_f1"] = float(calib["val_f1"])
                enriched["postprocessing"] = pred_meta.get("postprocessing", {})
                enriched["avg_inference_ms"] = pred_meta["avg_inference_ms"]
                enriched["total_inference_ms"] = pred_meta["total_inference_ms"]
                enriched["num_inferred_images"] = pred_meta["num_inferred_images"]

                export_results(
                    results=enriched,
                    output_path=eval_out_dir / "results.json",
                    force=True,
                )
                logger.info(
                    "s4_combo_complete",
                    model=model_name,
                    augment=aug_name,
                    seed=seed,
                    mAP_50=enriched["mAP_50"],
                    f1=enriched["f1"],
                )

    # 4. Dedicated GPU latency benchmark (preloaded, 50 warmup, CUDA events) & complexity profiling
    if config.eval.run_latency_benchmark and representative_model_dirs:
        benchmark_all_models(
            model_dirs=representative_model_dirs,
            data_dir=test_dir,
            output_path=S4_OUTPUT / LATENCY_FILENAME,
            device=config.eval.device,
        )

    if config.eval.run_complexity_profile and representative_model_dirs:
        profile_all_models(
            model_dirs=representative_model_dirs,
            output_path=S4_OUTPUT / COMPLEXITY_FILENAME,
            device=config.eval.device,
        )

    logger.info("s4_pipeline_complete")


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=S4Config,
        run_fn=run_pipeline,
        description="s4_evaluate pipeline",
        skip_fields=["eval"],
    )
