"""Validation-split operating-point threshold calibration for all three detector paradigms.

Sweeps a uniform grid of confidence thresholds strictly on validation predictions (saved at
the permissive score floor ``0.001``) to select the max-F1 operating point for precision,
recall, F1, and clean-board false-alarm evaluation. Thresholds are never applied to COCO AP.

Standalone usage:
    uv run python -m src.s4_evaluate.calibrate --predictions VAL_PRED.json --ground-truth VAL_GT.json
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import structlog
from pycocotools.coco import COCO

from src.coco_utils import operating_point_metrics, per_class_operating_point_counts
from src.constants import CALIBRATION_FILENAME, CALIBRATION_THRESHOLD_GRID, EVAL_IOU_THRESHOLD

logger = structlog.get_logger(__name__)


def _macro_f1_from_counts(counts: dict[int, dict[str, int]]) -> float:
    """Compute macro-averaged F1 across all classes with positive ground-truth support."""
    f1s: list[float] = []
    for entry in counts.values():
        if entry["support"] == 0:
            continue
        tp = entry["tp"]
        fp = entry["fp"]
        fn = entry["fn"]
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        f1s.append(f1)
    if not f1s:
        raise ValueError("Cannot compute macro-F1 when all classes have zero ground-truth support")
    return round(sum(f1s) / len(f1s), 4)


def calibrate_threshold(
    val_predictions: Path | str,
    val_ground_truth: Path | str,
    output_path: Path | str | None = None,
    thresholds: Sequence[float] = CALIBRATION_THRESHOLD_GRID,
    iou_threshold: float = EVAL_IOU_THRESHOLD,
) -> dict[str, Any]:
    """Select the max-F1 confidence operating point strictly on validation predictions."""
    pred_path = Path(val_predictions)
    gt_path = Path(val_ground_truth)
    if not pred_path.exists():
        raise FileNotFoundError(f"Validation predictions not found: {pred_path}")
    if not gt_path.exists():
        raise FileNotFoundError(f"Validation ground truth not found: {gt_path}")
    if not thresholds:
        raise ValueError("thresholds sequence must not be empty")

    coco_gt = COCO(str(gt_path))
    coco_dt = COCO(str(pred_path))
    pred_anns = coco_dt.loadAnns(coco_dt.getAnnIds())

    sweep: list[dict[str, Any]] = []
    best_micro: dict[str, Any] | None = None
    best_macro: dict[str, Any] | None = None

    for tau in thresholds:
        t_val = round(float(tau), 4)
        op = operating_point_metrics(coco_gt, pred_anns, conf_threshold=t_val, iou_threshold=iou_threshold)
        counts = per_class_operating_point_counts(coco_gt, pred_anns, conf_threshold=t_val, iou_threshold=iou_threshold)
        macro_f1 = _macro_f1_from_counts(counts)
        entry = {
            "threshold": t_val,
            "precision": op["precision"],
            "recall": op["recall"],
            "f1": op["f1"],
            "macro_f1": macro_f1,
        }
        sweep.append(entry)
        if best_micro is None or entry["f1"] > best_micro["f1"]:
            best_micro = entry
        if best_macro is None or entry["macro_f1"] > best_macro["macro_f1"]:
            best_macro = entry

    assert best_micro is not None and best_macro is not None
    result: dict[str, Any] = {
        "val_predictions": str(pred_path),
        "val_ground_truth": str(gt_path),
        "iou_threshold": iou_threshold,
        "best_threshold": float(best_micro["threshold"]),
        "val_precision": float(best_micro["precision"]),
        "val_recall": float(best_micro["recall"]),
        "val_f1": float(best_micro["f1"]),
        "best_macro_f1_threshold": float(best_macro["threshold"]),
        "val_macro_f1": float(best_macro["macro_f1"]),
        "sweep": sweep,
    }

    resolved_out = Path(output_path) if output_path is not None else pred_path.parent / CALIBRATION_FILENAME
    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    logger.info(
        "threshold_calibrated",
        output=str(resolved_out),
        best_threshold=result["best_threshold"],
        val_f1=result["val_f1"],
        val_precision=result["val_precision"],
        val_recall=result["val_recall"],
    )
    return result
