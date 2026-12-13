"""Quantitative foreground-vs-background visual contrast, SNR, and scale analysis per defect class.

Computes empirical CIE Lab color difference (Delta E_76), luminance Weber contrast,
local spatial SNR, and COCO bounding-box area scale buckets (small/medium/large at
960x384) directly from annotated defect boxes and their surrounding wood-grain rings.
Also computes Spearman rank correlations with observed per-class AP when available.

Standalone usage:
    uv run python -m src.s5_analysis.signal_analysis [--split-dir PATH]
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import structlog

from src.constants import (
    CLASS_NAMES,
    ID_TO_CLASS,
    S5_OUTPUT,
    SIGNAL_ANALYSIS_FILENAME,
    SPLIT_DATASET,
    TARGET_IMG_HEIGHT,
    TARGET_IMG_WIDTH,
    TEST_SPLIT,
)

logger = structlog.get_logger(__name__)

COCO_SMALL_AREA_MAX = 32.0 * 32.0
COCO_MEDIUM_AREA_MAX = 96.0 * 96.0


def _spearman_rank_corr(x: list[float], y: list[float]) -> dict[str, float] | None:
    """Compute Spearman rank correlation using scipy if available, else exact rank Pearson."""
    if len(x) < 3 or len(x) != len(y):
        return None
    try:
        from scipy.stats import spearmanr

        res = spearmanr(x, y)
        return {"rho": round(float(res.statistic), 4), "p_value": round(float(res.pvalue), 6)}
    except ImportError:
        rx = np.argsort(np.argsort(np.asarray(x, dtype=float))).astype(float)
        ry = np.argsort(np.argsort(np.asarray(y, dtype=float))).astype(float)
        rho = float(np.corrcoef(rx, ry)[0, 1])
        return {"rho": round(rho, 4), "p_value": float("nan")}


def _bgr_to_cie_lab(img_bgr: np.ndarray) -> np.ndarray:
    """Convert uint8 BGR image to standard CIE Lab float32 (L* in [0,100], a*,b* in [-128,127])."""
    lab_u8 = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    lab = np.empty_like(lab_u8)
    lab[..., 0] = lab_u8[..., 0] * (100.0 / 255.0)
    lab[..., 1] = lab_u8[..., 1] - 128.0
    lab[..., 2] = lab_u8[..., 2] - 128.0
    return lab


def analyze_defect_signal(
    split_dir: Path | str | None = None,
    aggregated: dict[str, Any] | None = None,
    output_path: Path | str | None = None,
    ring_margin_ratio: float = 0.5,
) -> dict[str, Any]:
    """Compute per-class foreground/background contrast, Lab Delta E, SNR, and COCO scale buckets."""
    resolved_split = Path(split_dir or (SPLIT_DATASET / TEST_SPLIT))
    coco_path = resolved_split / "_annotations.coco.json"
    if not coco_path.exists():
        raise FileNotFoundError(f"COCO annotations not found for signal analysis: {coco_path}")
    coco = json.loads(coco_path.read_text(encoding="utf-8"))

    anns_by_img: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for ann in coco["annotations"]:
        anns_by_img[int(ann["image_id"])].append(ann)

    per_class_records: dict[str, list[dict[str, float | str]]] = {c: [] for c in CLASS_NAMES}

    for im in coco["images"]:
        img_id = int(im["id"])
        anns = anns_by_img.get(img_id, [])
        if not anns:
            continue
        img_path = resolved_split / str(im["file_name"])
        img_bgr = cv2.imread(str(img_path))
        if img_bgr is None:
            raise FileNotFoundError(f"Cannot read image for signal analysis: {img_path}")

        h, w = img_bgr.shape[:2]
        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
        lab = _bgr_to_cie_lab(img_bgr)

        # Build union defect mask so background ring excludes neighboring defects
        defect_union = np.zeros((h, w), dtype=np.bool_)
        box_xyxy_list: list[tuple[int, int, int, int, str]] = []
        for ann in anns:
            x, y, bw, bh = (float(v) for v in ann["bbox"])
            x1 = max(0, int(round(x)))
            y1 = max(0, int(round(y)))
            x2 = min(w, int(round(x + bw)))
            y2 = min(h, int(round(y + bh)))
            if x2 <= x1 or y2 <= y1:
                continue
            defect_union[y1:y2, x1:x2] = True
            box_xyxy_list.append((x1, y1, x2, y2, ID_TO_CLASS[int(ann["category_id"])]))

        scale_x = TARGET_IMG_WIDTH / float(w)
        scale_y = TARGET_IMG_HEIGHT / float(h)

        for x1, y1, x2, y2, cname in box_xyxy_list:
            bw_px = x2 - x1
            bh_px = y2 - y1
            pad = max(8, int(round(ring_margin_ratio * max(bw_px, bh_px))))
            rx1 = max(0, x1 - pad)
            ry1 = max(0, y1 - pad)
            rx2 = min(w, x2 + pad)
            ry2 = min(h, y2 + pad)

            bg_mask = ~defect_union[ry1:ry2, rx1:rx2]
            if int(bg_mask.sum()) < 16:
                continue

            fg_gray = gray[y1:y2, x1:x2]
            bg_gray = gray[ry1:ry2, rx1:rx2][bg_mask]
            fg_lab = lab[y1:y2, x1:x2].reshape(-1, 3)
            bg_lab = lab[ry1:ry2, rx1:rx2][bg_mask]

            fg_mean_y = float(np.mean(fg_gray))
            bg_mean_y = float(np.mean(bg_gray))
            bg_std_y = float(np.std(bg_gray))
            weber_contrast = abs(fg_mean_y - bg_mean_y) / max(bg_mean_y, 1.0)
            local_snr = abs(fg_mean_y - bg_mean_y) / max(bg_std_y, 1.0)
            delta_e76 = float(np.linalg.norm(np.mean(fg_lab, axis=0) - np.mean(bg_lab, axis=0)))

            eval_area = (bw_px * scale_x) * (bh_px * scale_y)
            if eval_area < COCO_SMALL_AREA_MAX:
                bucket = "small"
            elif eval_area < COCO_MEDIUM_AREA_MAX:
                bucket = "medium"
            else:
                bucket = "large"

            per_class_records[cname].append(
                {
                    "delta_e76": delta_e76,
                    "weber_contrast": weber_contrast,
                    "local_snr": local_snr,
                    "eval_area_px2": eval_area,
                    "scale_bucket": bucket,
                }
            )

    per_class_summary: dict[str, Any] = {}
    for cname in CLASS_NAMES:
        recs = per_class_records[cname]
        if not recs:
            per_class_summary[cname] = {"count": 0}
            continue
        de_arr = np.array([float(r["delta_e76"]) for r in recs])
        wc_arr = np.array([float(r["weber_contrast"]) for r in recs])
        snr_arr = np.array([float(r["local_snr"]) for r in recs])
        area_arr = np.array([float(r["eval_area_px2"]) for r in recs])
        buckets = [str(r["scale_bucket"]) for r in recs]
        n = len(recs)
        per_class_summary[cname] = {
            "count": n,
            "delta_e76_median": round(float(np.median(de_arr)), 2),
            "delta_e76_iqr": round(float(np.percentile(de_arr, 75) - np.percentile(de_arr, 25)), 2),
            "delta_e76_mean": round(float(np.mean(de_arr)), 2),
            "weber_contrast_median": round(float(np.median(wc_arr)), 4),
            "local_snr_median": round(float(np.median(snr_arr)), 3),
            "eval_area_px2_median": round(float(np.median(area_arr)), 1),
            "scale_fractions": {
                "small": round(buckets.count("small") / n, 3),
                "medium": round(buckets.count("medium") / n, 3),
                "large": round(buckets.count("large") / n, 3),
            },
        }

    # Optional rank correlation against mean per-class AP across models
    correlations: dict[str, Any] = {}
    if aggregated:
        rows = aggregated.get("summary_rows", aggregated.get("rows", []))
        if rows:
            mean_ap50_by_cls: dict[str, float] = {}
            mean_ap95_by_cls: dict[str, float] = {}
            for cname in CLASS_NAMES:
                v50 = [float(r["per_class_ap"][cname]) for r in rows if cname in (r.get("per_class_ap") or {})]
                v95 = [
                    float(r["per_class_ap_50_95"][cname]) for r in rows if cname in (r.get("per_class_ap_50_95") or {})
                ]
                if v50:
                    mean_ap50_by_cls[cname] = float(np.mean(v50))
                if v95:
                    mean_ap95_by_cls[cname] = float(np.mean(v95))

            valid_cls = [c for c in CLASS_NAMES if per_class_summary[c]["count"] > 0 and c in mean_ap50_by_cls]
            if len(valid_cls) >= 3:
                de_vec = [float(per_class_summary[c]["delta_e76_median"]) for c in valid_cls]
                snr_vec = [float(per_class_summary[c]["local_snr_median"]) for c in valid_cls]
                area_vec = [float(per_class_summary[c]["eval_area_px2_median"]) for c in valid_cls]
                cnt_vec = [float(per_class_summary[c]["count"]) for c in valid_cls]
                ap50_vec = [mean_ap50_by_cls[c] for c in valid_cls]
                correlations["ap50_vs_delta_e76"] = _spearman_rank_corr(de_vec, ap50_vec)
                correlations["ap50_vs_local_snr"] = _spearman_rank_corr(snr_vec, ap50_vec)
                correlations["ap50_vs_median_area"] = _spearman_rank_corr(area_vec, ap50_vec)
                correlations["ap50_vs_class_count"] = _spearman_rank_corr(cnt_vec, ap50_vec)

    report: dict[str, Any] = {
        "split_dir": str(resolved_split),
        "eval_resolution_hw": [TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH],
        "ring_margin_ratio": ring_margin_ratio,
        "per_class": per_class_summary,
        "spearman_correlations": correlations,
    }

    resolved_out = Path(output_path or (S5_OUTPUT / SIGNAL_ANALYSIS_FILENAME))
    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    logger.info("signal_analysis_complete", output=str(resolved_out), correlations=correlations)
    return report
