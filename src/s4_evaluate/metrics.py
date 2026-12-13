"""Unified COCO detection metrics, score-floor sensitivity, size-stratified AP, and operating-point evaluation.

All COCO ranking metrics (``mAP@0.5``, ``mAP@0.5:0.95``, ``mAP@0.75``, ``AP_small``,
``AP_medium``, ``AP_large``, per-class AP) are computed from a single shared ``COCOeval``
on permissive-floor predictions (``conf >= 0.001``, ``maxDets=[1, 10, 100]``). Operating-point
precision, recall, F1, and clean-board false-alarm rates are evaluated strictly at the
validation-calibrated threshold.

Standalone usage:
    uv run python -m src.s4_evaluate.metrics [--predictions PATH] [--ground-truth PATH]
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import numpy as np
import structlog
from pycocotools.coco import COCO
from pycocotools.cocoeval import COCOeval

from src.caching import config_fingerprint, run_cached_step
from src.coco_utils import operating_point_metrics, per_class_operating_point_counts
from src.constants import (
    COCO_MAX_DETS,
    EVAL_FLOOR_SENSITIVITY_GRID,
    EVAL_IOU_THRESHOLD,
    EVAL_SCORE_FLOOR,
    ID_TO_CLASS,
    S4_OUTPUT,
)

logger = structlog.get_logger(__name__)


def _coco_eval_from_anns(
    coco_gt: COCO,
    pred_anns: list[dict[str, Any]],
    max_dets: Sequence[int] = COCO_MAX_DETS,
) -> COCOeval:
    """Run ``COCOeval`` on an in-memory filtered prediction list with harmonized ``maxDets``."""
    if pred_anns:
        coco_dt = coco_gt.loadRes(cast(Any, pred_anns))
    else:
        coco_dt = COCO()
        coco_dt.dataset = {
            "images": coco_gt.dataset["images"],
            "categories": coco_gt.dataset["categories"],
            "annotations": [],
        }
        coco_dt.createIndex()

    coco_eval = COCOeval(coco_gt, coco_dt, "bbox")
    coco_eval.params.maxDets = list(max_dets)
    coco_eval.evaluate()
    coco_eval.accumulate()
    coco_eval.summarize()
    return coco_eval


def _safe_coco_stat(val: float) -> float | None:
    """Convert pycocotools sentinel ``-1.0`` (empty area bucket) to ``None``."""
    return None if val < 0 else round(float(val), 4)


def _clean_board_false_alarms(
    coco_gt: COCO,
    pred_anns: Sequence[dict[str, Any]],
    conf_threshold: float,
) -> dict[str, Any]:
    """Compute false-alarm metrics on clean (defect-free) ground-truth images."""
    gt_imgs_with_anns = {int(ann["image_id"]) for ann in coco_gt.loadAnns(coco_gt.getAnnIds())}
    all_img_ids = [int(img_id) for img_id in coco_gt.getImgIds()]
    clean_img_ids = {img_id for img_id in all_img_ids if img_id not in gt_imgs_with_anns}

    fp_by_clean_img: dict[int, int] = dict.fromkeys(clean_img_ids, 0)
    for pred in pred_anns:
        if float(pred.get("score", 0.0)) < conf_threshold:
            continue
        img_id = int(pred["image_id"])
        if img_id in fp_by_clean_img:
            fp_by_clean_img[img_id] += 1

    n_clean = len(clean_img_ids)
    total_fp = sum(fp_by_clean_img.values())
    images_with_fp = sum(1 for c in fp_by_clean_img.values() if c > 0)
    return {
        "clean_image_count": n_clean,
        "clean_images_with_fp": images_with_fp,
        "clean_total_fp": total_fp,
        "false_alarm_rate": round(images_with_fp / n_clean, 4) if n_clean > 0 else None,
        "mean_fp_per_clean_image": round(total_fp / n_clean, 4) if n_clean > 0 else None,
    }


def _operating_point_bundle(
    coco_gt: COCO,
    pred_anns: Sequence[dict[str, Any]],
    threshold: float,
    iou_threshold: float = EVAL_IOU_THRESHOLD,
) -> dict[str, Any]:
    """Compute overall P/R/F1, per-class counts, and clean-board FP metrics at ``threshold``."""
    op = operating_point_metrics(coco_gt, pred_anns, conf_threshold=threshold, iou_threshold=iou_threshold)
    raw_counts = per_class_operating_point_counts(
        coco_gt, pred_anns, conf_threshold=threshold, iou_threshold=iou_threshold
    )
    per_class: dict[str, dict[str, Any]] = {}
    for cid in sorted(raw_counts):
        cname = ID_TO_CLASS[cid]
        c = raw_counts[cid]
        tp, fp, fn, sup = c["tp"], c["fp"], c["fn"], c["support"]
        prec = round(tp / (tp + fp), 4) if (tp + fp) > 0 else None
        rec = round(tp / sup, 4) if sup > 0 else None
        per_class[cname] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "support": sup,
            "precision": prec,
            "recall": rec,
        }
    return {
        "threshold": round(float(threshold), 4),
        "precision": op["precision"],
        "recall": op["recall"],
        "f1": op["f1"],
        "per_class": per_class,
        "clean_board_false_alarms": _clean_board_false_alarms(coco_gt, pred_anns, threshold),
    }


def compute_metrics(
    predictions: Path | str,
    ground_truth: Path | str,
    operating_threshold: float,
    baseline_threshold: float | None = None,
    score_floor: float = EVAL_SCORE_FLOOR,
    floor_sensitivity_grid: Sequence[float] = EVAL_FLOOR_SENSITIVITY_GRID,
    output_path: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Compute unified permissive-floor COCO metrics and calibrated operating-point metrics."""
    resolved_output = Path(output_path or S4_OUTPUT / "metrics.json")

    def _compute() -> dict[str, Any]:
        gt_path = Path(ground_truth)
        pred_path = Path(predictions)

        if not gt_path.exists():
            raise FileNotFoundError(f"Ground truth not found: {gt_path}")
        if not pred_path.exists():
            raise FileNotFoundError(f"Predictions not found: {pred_path}")

        coco_gt = COCO(str(gt_path))
        pred_payload = json.loads(pred_path.read_text(encoding="utf-8"))
        all_preds: list[dict[str, Any]] = pred_payload.get("annotations", [])

        # Primary COCO AP evaluated strictly at the permissive score_floor
        floor_preds = [p for p in all_preds if float(p.get("score", 0.0)) >= score_floor]
        coco_eval = _coco_eval_from_anns(coco_gt, floor_preds, max_dets=COCO_MAX_DETS)
        stats = coco_eval.stats

        mAP_50_95 = float(stats[0])
        mAP_50 = float(stats[1])
        mAP_75 = float(stats[2])
        ap_small = _safe_coco_stat(float(stats[3]))
        ap_medium = _safe_coco_stat(float(stats[4]))
        ap_large = _safe_coco_stat(float(stats[5]))
        ar_100 = _safe_coco_stat(float(stats[8]))

        P = coco_eval.eval["precision"]
        per_class_ap: dict[str, float] = {}
        per_class_ap_50_95: dict[str, float] = {}
        cat_ids = coco_gt.getCatIds()
        for i, cat in enumerate(coco_gt.loadCats(cat_ids)):
            cat_name = cat.get("name")
            if cat_name is None:
                raise ValueError(f"Ground truth category at index {i} is missing its name")
            p_class = P[0, :, i, 0, 2]
            valid_p_class = p_class[p_class > -1]
            if len(valid_p_class) == 0:
                raise ValueError(f"No valid AP@50 samples for ground truth category {cat_name!r}")
            per_class_ap[cat_name] = round(float(np.mean(valid_p_class)), 4)

            p_strict = P[:, :, i, 0, 2]
            valid_p_strict = p_strict[p_strict > -1]
            if len(valid_p_strict) == 0:
                raise ValueError(f"No valid AP@50:95 samples for ground truth category {cat_name!r}")
            per_class_ap_50_95[cat_name] = round(float(np.mean(valid_p_strict)), 4)

        # Score-floor stability audit (e.g. 0.001 vs 0.01 vs 0.05)
        floor_sensitivity: dict[str, dict[str, Any]] = {}
        for floor_val in floor_sensitivity_grid:
            f_key = f"{floor_val:.3f}"
            if abs(floor_val - score_floor) < 1e-9:
                floor_sensitivity[f_key] = {
                    "mAP_50": round(mAP_50, 4),
                    "mAP_50_95": round(mAP_50_95, 4),
                    "num_predictions": len(floor_preds),
                }
            else:
                sub_preds = [p for p in all_preds if float(p.get("score", 0.0)) >= floor_val]
                sub_eval = _coco_eval_from_anns(coco_gt, sub_preds, max_dets=COCO_MAX_DETS)
                floor_sensitivity[f_key] = {
                    "mAP_50": round(float(sub_eval.stats[1]), 4),
                    "mAP_50_95": round(float(sub_eval.stats[0]), 4),
                    "num_predictions": len(sub_preds),
                }

        op_primary = _operating_point_bundle(coco_gt, all_preds, threshold=operating_threshold)
        op_baseline = (
            _operating_point_bundle(coco_gt, all_preds, threshold=baseline_threshold)
            if baseline_threshold is not None
            else None
        )

        metrics: dict[str, Any] = {
            "score_floor": score_floor,
            "max_dets": list(COCO_MAX_DETS),
            "mAP_50": round(mAP_50, 6),
            "mAP_50_95": round(mAP_50_95, 6),
            "mAP_75": round(mAP_75, 6),
            "ap_small": ap_small,
            "ap_medium": ap_medium,
            "ap_large": ap_large,
            "ar_100": ar_100,
            "per_class_ap": per_class_ap,
            "per_class_ap_50_95": per_class_ap_50_95,
            "floor_sensitivity": floor_sensitivity,
            "operating_threshold": op_primary["threshold"],
            "precision": op_primary["precision"],
            "recall": op_primary["recall"],
            "f1": op_primary["f1"],
            "per_class_operating_point": op_primary["per_class"],
            "clean_board_false_alarms": op_primary["clean_board_false_alarms"],
            "operating_point_baseline_threshold": op_baseline,
            "num_images": len(coco_gt.getImgIds()),
            "num_predictions_at_floor": len(floor_preds),
        }

        resolved_output.parent.mkdir(parents=True, exist_ok=True)
        resolved_output.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        logger.info(
            "metrics_complete",
            output=str(resolved_output),
            mAP_50=metrics["mAP_50"],
            mAP_50_95=metrics["mAP_50_95"],
            f1=metrics["f1"],
            op_thr=metrics["operating_threshold"],
        )
        return metrics

    return run_cached_step(
        step_name="metrics",
        target_path=resolved_output,
        fn=_compute,
        force=force,
        loader=lambda p: json.loads(p.read_text(encoding="utf-8")),
        fingerprint=config_fingerprint(
            {
                "predictions": str(predictions),
                "ground_truth": str(ground_truth),
                "operating_threshold": operating_threshold,
                "baseline_threshold": baseline_threshold,
                "score_floor": score_floor,
                "floor_sensitivity_grid": list(floor_sensitivity_grid),
            }
        ),
    )
