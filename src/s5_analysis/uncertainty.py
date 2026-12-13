"""Paired board-cluster & image-level bootstrap uncertainty and Holm-Bonferroni permutation tests.

Keeps test-sample uncertainty (paired cluster bootstrap over physical test boards and
image-level sensitivity check) explicitly distinct from training run-to-run variability
(``mean ± std`` across seeds 42-44), and reports raw supports (boxes, images, boards).

Standalone usage:
    uv run python -m src.s5_analysis.uncertainty --gt TEST_GT.json --results-dir partials/s4_evaluate
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, cast

import numpy as np
import structlog
from pycocotools.coco import COCO
from pycocotools.cocoeval import COCOeval

from src.coco_utils import _bbox_iou_xywh
from src.constants import (
    BOOTSTRAP_ALPHA,
    BOOTSTRAP_NUM_RESAMPLES,
    CLASS_NAMES,
    COCO_MAX_DETS,
    DEFAULT_SEED,
    EVAL_IOU_THRESHOLD,
    EVAL_SCORE_FLOOR,
    ID_TO_CLASS,
    PERMUTATION_NUM_RESAMPLES,
    S4_OUTPUT,
    S5_OUTPUT,
    SPLIT_DATASET,
    TEST_SPLIT,
    UNCERTAINTY_FILENAME,
)
from src.utils import parse_board_id

logger = structlog.get_logger(__name__)

COCO_RECALL_GRID = np.linspace(0.0, 1.0, 101)


def _extract_per_image_coco_matches(
    coco_gt: COCO,
    pred_anns: list[dict[str, Any]],
    score_floor: float = EVAL_SCORE_FLOOR,
) -> dict[int, dict[int, dict[str, Any]]]:
    """Run ``COCOeval.evaluate()`` once and cache per-image, per-class match tables.

    Returns ``matches[cat_id][img_id] = {"scores": np.ndarray, "matches": np.ndarray (T, D), "num_gt": int}``.
    Because COCO matching is independent across images, weighted accumulation over these
    cached tables reproduces exact COCO AP@0.5 and AP@0.5:0.95 for any bootstrap resample.
    """
    filtered = [p for p in pred_anns if float(p.get("score", 0.0)) >= score_floor]
    if filtered:
        coco_dt = coco_gt.loadRes(cast(Any, filtered))
    else:
        coco_dt = COCO()
        coco_dt.dataset = {
            "images": coco_gt.dataset["images"],
            "categories": coco_gt.dataset["categories"],
            "annotations": [],
        }
        coco_dt.createIndex()

    coco_eval = COCOeval(coco_gt, coco_dt, "bbox")
    coco_eval.params.maxDets = list(COCO_MAX_DETS)
    coco_eval.params.areaRng = [[0.0, 1e10]]
    coco_eval.params.areaRngLbl = ["all"]
    coco_eval.evaluate()

    max_det = COCO_MAX_DETS[-1]
    cat_ids = list(coco_eval.params.catIds)
    img_ids = list(coco_eval.params.imgIds)
    num_iou = len(coco_eval.params.iouThrs)

    # Pre-populate empty records for every (cat_id, img_id)
    cache: dict[int, dict[int, dict[str, Any]]] = {
        int(cid): {
            int(iid): {
                "scores": np.empty(0, dtype=np.float64),
                "tp_mask": np.empty((num_iou, 0), dtype=np.bool_),
                "fp_mask": np.empty((num_iou, 0), dtype=np.bool_),
                "num_gt": 0,
            }
            for iid in img_ids
        }
        for cid in cat_ids
    }

    for entry in coco_eval.evalImgs:
        if entry is None:
            continue
        if int(entry["maxDet"]) != max_det:
            continue
        cid = int(entry["category_id"])
        iid = int(entry["image_id"])
        dt_scores = np.asarray(entry["dtScores"], dtype=np.float64)
        dt_matches = np.asarray(entry["dtMatches"], dtype=np.float64)
        dt_ignore = np.asarray(entry["dtIgnore"], dtype=np.bool_)
        gt_ignore = np.asarray(entry["gtIgnore"], dtype=np.bool_)

        tp_mask = (dt_matches > 0) & (~dt_ignore)
        fp_mask = (dt_matches == 0) & (~dt_ignore)
        cache[cid][iid] = {
            "scores": dt_scores,
            "tp_mask": tp_mask,
            "fp_mask": fp_mask,
            "num_gt": int(np.sum(~gt_ignore)),
        }
    return cache


def compute_map_from_cached_matches(
    match_cache: dict[int, dict[int, dict[str, Any]]],
    img_ids: list[int],
    weights: np.ndarray,
) -> tuple[float, float]:
    """Compute exact COCO ``(mAP@0.5, mAP@0.5:0.95)`` for integer-weighted image resamples."""
    active_indices = np.where(weights > 0)[0]
    if len(active_indices) == 0:
        return 0.0, 0.0

    ap50_per_class: list[float] = []
    ap5095_per_class: list[float] = []

    for cid in sorted(match_cache.keys()):
        cat_entries = match_cache[cid]
        total_gt = 0
        score_chunks: list[np.ndarray] = []
        tp_chunks: list[np.ndarray] = []
        fp_chunks: list[np.ndarray] = []

        for idx in active_indices:
            w = int(weights[idx])
            entry = cat_entries[img_ids[idx]]
            total_gt += w * entry["num_gt"]
            if entry["scores"].size > 0:
                if w == 1:
                    score_chunks.append(entry["scores"])
                    tp_chunks.append(entry["tp_mask"])
                    fp_chunks.append(entry["fp_mask"])
                else:
                    score_chunks.append(np.tile(entry["scores"], w))
                    tp_chunks.append(np.tile(entry["tp_mask"], (1, w)))
                    fp_chunks.append(np.tile(entry["fp_mask"], (1, w)))

        if total_gt == 0:
            continue
        if not score_chunks:
            ap50_per_class.append(0.0)
            ap5095_per_class.append(0.0)
            continue

        scores = np.concatenate(score_chunks)
        order = np.argsort(-scores, kind="mergesort")
        tps = np.concatenate(tp_chunks, axis=1)[:, order]
        fps = np.concatenate(fp_chunks, axis=1)[:, order]

        tp_cum = np.cumsum(tps, axis=1, dtype=np.float64)
        fp_cum = np.cumsum(fps, axis=1, dtype=np.float64)
        recalls = tp_cum / float(total_gt)
        precisions = tp_cum / np.maximum(tp_cum + fp_cum, np.spacing(1))

        # Standard COCO monotonic precision envelope from right to left
        prec_env = np.maximum.accumulate(precisions[:, ::-1], axis=1)[:, ::-1]
        num_iou = prec_env.shape[0]
        ap_by_iou = np.zeros(num_iou, dtype=np.float64)
        for t in range(num_iou):
            inds = np.searchsorted(recalls[t], COCO_RECALL_GRID, side="left")
            q = np.zeros(len(COCO_RECALL_GRID), dtype=np.float64)
            valid = inds < len(prec_env[t])
            q[valid] = prec_env[t][inds[valid]]
            ap_by_iou[t] = float(np.mean(q))

        ap50_per_class.append(float(ap_by_iou[0]))
        ap5095_per_class.append(float(np.mean(ap_by_iou)))

    if not ap50_per_class:
        return 0.0, 0.0
    return float(np.mean(ap50_per_class)), float(np.mean(ap5095_per_class))


def _per_image_operating_counts(
    coco_gt: COCO,
    pred_anns: list[dict[str, Any]],
    img_ids: list[int],
    conf_threshold: float,
    iou_threshold: float = EVAL_IOU_THRESHOLD,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return per-image ``(tp, fp, fn)`` arrays aligned with ``img_ids`` at ``conf_threshold``."""
    gt_by_key: dict[tuple[int, int], list[Any]] = defaultdict(list)
    for ann in coco_gt.loadAnns(coco_gt.getAnnIds()):
        if ann.get("iscrowd", 0):
            continue
        gt_by_key[(int(ann["image_id"]), int(ann["category_id"]))].append(ann)

    idx_map = {iid: i for i, iid in enumerate(img_ids)}
    tp = np.zeros(len(img_ids), dtype=np.int64)
    fp = np.zeros(len(img_ids), dtype=np.int64)
    fn = np.zeros(len(img_ids), dtype=np.int64)

    matched: set[tuple[tuple[int, int], int]] = set()
    candidates = [p for p in pred_anns if float(p.get("score", 0.0)) >= conf_threshold]
    candidates.sort(key=lambda p: float(p.get("score", 0.0)), reverse=True)

    for pred in candidates:
        iid = int(pred["image_id"])
        if iid not in idx_map:
            continue
        key = (iid, int(pred["category_id"]))
        best_iou = iou_threshold
        best_idx = -1
        for g_idx, gt_ann in enumerate(gt_by_key.get(key, [])):
            if (key, g_idx) in matched:
                continue
            iou = _bbox_iou_xywh(pred["bbox"], gt_ann["bbox"])
            if iou >= best_iou:
                best_iou = iou
                best_idx = g_idx
        if best_idx >= 0:
            matched.add((key, best_idx))
            tp[idx_map[iid]] += 1
        else:
            fp[idx_map[iid]] += 1

    for key, anns in gt_by_key.items():
        iid = key[0]
        if iid not in idx_map:
            continue
        for g_idx in range(len(anns)):
            if (key, g_idx) not in matched:
                fn[idx_map[iid]] += 1

    return tp, fp, fn


def _f1_from_weighted_counts(tp: np.ndarray, fp: np.ndarray, fn: np.ndarray, weights: np.ndarray) -> float:
    """Compute micro-F1 from integer-weighted per-image TP/FP/FN counts."""
    t_tp = float(np.dot(weights, tp))
    t_fp = float(np.dot(weights, fp))
    t_fn = float(np.dot(weights, fn))
    denom = 2.0 * t_tp + t_fp + t_fn
    return (2.0 * t_tp / denom) if denom > 0.0 else 0.0


def holm_bonferroni(p_values: list[float]) -> list[float]:
    """Compute Holm-Bonferroni adjusted p-values preserving original order."""
    m = len(p_values)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: p_values[i])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, orig_idx in enumerate(order):
        val = min(1.0, p_values[orig_idx] * (m - rank))
        running_max = max(running_max, val)
        adjusted[orig_idx] = round(running_max, 6)
    return adjusted


def paired_cluster_bootstrap_and_permutation(
    coco_gt: COCO,
    preds_a: list[dict[str, Any]],
    preds_b: list[dict[str, Any]],
    thr_a: float,
    thr_b: float,
    *,
    cluster_level: str = "board",
    num_resamples: int = BOOTSTRAP_NUM_RESAMPLES,
    num_permutations: int = PERMUTATION_NUM_RESAMPLES,
    seed: int = DEFAULT_SEED,
    score_floor: float = EVAL_SCORE_FLOOR,
) -> dict[str, Any]:
    """Compute paired bootstrap 95% CIs and paired sign-flip permutation p-values for ``A - B``.

    Supports ``cluster_level="board"`` (resamples physical boards preserving intra-board
    dependence) and ``cluster_level="image"`` (image-level sensitivity check).
    """
    if cluster_level not in ("board", "image"):
        raise ValueError(f"Unsupported cluster_level {cluster_level!r}; expected 'board' or 'image'")

    img_infos = sorted(coco_gt.loadImgs(coco_gt.getImgIds()), key=lambda x: int(x["id"]))
    img_ids = [int(im["id"]) for im in img_infos]
    n_imgs = len(img_ids)

    clusters: dict[str, list[int]] = defaultdict(list)
    for idx, im in enumerate(img_infos):
        if cluster_level == "board":
            cid, _ = parse_board_id(str(im["file_name"]))
            clusters[cid].append(idx)
        else:
            clusters[str(im["id"])].append(idx)

    cluster_keys = sorted(clusters.keys())
    n_clusters = len(cluster_keys)
    cluster_index_lists = [clusters[k] for k in cluster_keys]

    cache_a = _extract_per_image_coco_matches(coco_gt, preds_a, score_floor=score_floor)
    cache_b = _extract_per_image_coco_matches(coco_gt, preds_b, score_floor=score_floor)
    tp_a, fp_a, fn_a = _per_image_operating_counts(coco_gt, preds_a, img_ids, conf_threshold=thr_a)
    tp_b, fp_b, fn_b = _per_image_operating_counts(coco_gt, preds_b, img_ids, conf_threshold=thr_b)

    unit_w = np.ones(n_imgs, dtype=np.int64)
    a_50, a_95 = compute_map_from_cached_matches(cache_a, img_ids, unit_w)
    b_50, b_95 = compute_map_from_cached_matches(cache_b, img_ids, unit_w)
    a_f1 = _f1_from_weighted_counts(tp_a, fp_a, fn_a, unit_w)
    b_f1 = _f1_from_weighted_counts(tp_b, fp_b, fn_b, unit_w)

    obs_d50 = a_50 - b_50
    obs_d95 = a_95 - b_95
    obs_df1 = a_f1 - b_f1

    rng = np.random.default_rng(seed)
    boot_d50 = np.empty(num_resamples, dtype=np.float64)
    boot_d95 = np.empty(num_resamples, dtype=np.float64)
    boot_df1 = np.empty(num_resamples, dtype=np.float64)

    for b in range(num_resamples):
        sampled_clusters = rng.integers(0, n_clusters, size=n_clusters)
        w = np.zeros(n_imgs, dtype=np.int64)
        for c_idx in sampled_clusters:
            for img_pos in cluster_index_lists[int(c_idx)]:
                w[img_pos] += 1
        m50_a, m95_a = compute_map_from_cached_matches(cache_a, img_ids, w)
        m50_b, m95_b = compute_map_from_cached_matches(cache_b, img_ids, w)
        boot_d50[b] = m50_a - m50_b
        boot_d95[b] = m95_a - m95_b
        boot_df1[b] = _f1_from_weighted_counts(tp_a, fp_a, fn_a, w) - _f1_from_weighted_counts(tp_b, fp_b, fn_b, w)

    # Paired cluster-level permutation test: swap A and B labels within each cluster independently
    perm_d50_ge = 0
    perm_d95_ge = 0
    perm_df1_ge = 0
    cat_ids = sorted(cache_a.keys())

    for _ in range(num_permutations):
        swap_cluster = rng.random(n_clusters) < 0.5
        swap_img = np.zeros(n_imgs, dtype=np.bool_)
        for c_idx, do_swap in enumerate(swap_cluster):
            if do_swap:
                for img_pos in cluster_index_lists[c_idx]:
                    swap_img[img_pos] = True

        # Build swapped match caches referencing existing numpy arrays (zero array copying)
        swapped_a: dict[int, dict[int, dict[str, Any]]] = {}
        swapped_b: dict[int, dict[int, dict[str, Any]]] = {}
        for cid in cat_ids:
            ca, cb = cache_a[cid], cache_b[cid]
            sa: dict[int, dict[str, Any]] = {}
            sb: dict[int, dict[str, Any]] = {}
            for pos, iid in enumerate(img_ids):
                if swap_img[pos]:
                    sa[iid] = cb[iid]
                    sb[iid] = ca[iid]
                else:
                    sa[iid] = ca[iid]
                    sb[iid] = cb[iid]
            swapped_a[cid] = sa
            swapped_b[cid] = sb

        pm50_a, pm95_a = compute_map_from_cached_matches(swapped_a, img_ids, unit_w)
        pm50_b, pm95_b = compute_map_from_cached_matches(swapped_b, img_ids, unit_w)
        if abs(pm50_a - pm50_b) >= abs(obs_d50) - 1e-12:
            perm_d50_ge += 1
        if abs(pm95_a - pm95_b) >= abs(obs_d95) - 1e-12:
            perm_d95_ge += 1

        p_tp_a = np.where(swap_img, tp_b, tp_a)
        p_fp_a = np.where(swap_img, fp_b, fp_a)
        p_fn_a = np.where(swap_img, fn_b, fn_a)
        p_tp_b = np.where(swap_img, tp_a, tp_b)
        p_fp_b = np.where(swap_img, fp_a, fp_b)
        p_fn_b = np.where(swap_img, fn_a, fn_b)
        pf1_diff = _f1_from_weighted_counts(p_tp_a, p_fp_a, p_fn_a, unit_w) - _f1_from_weighted_counts(
            p_tp_b, p_fp_b, p_fn_b, unit_w
        )
        if abs(pf1_diff) >= abs(obs_df1) - 1e-12:
            perm_df1_ge += 1

    lo_q = 100.0 * (BOOTSTRAP_ALPHA / 2.0)
    hi_q = 100.0 * (1.0 - BOOTSTRAP_ALPHA / 2.0)

    def _pack(obs: float, arr: np.ndarray, ge_cnt: int) -> dict[str, float]:
        return {
            "delta": round(float(obs), 4),
            "ci_lo": round(float(np.percentile(arr, lo_q)), 4),
            "ci_hi": round(float(np.percentile(arr, hi_q)), 4),
            "se": round(float(np.std(arr, ddof=1)), 4),
            "p_value": round((ge_cnt + 1.0) / (num_permutations + 1.0), 6),
        }

    return {
        "cluster_level": cluster_level,
        "num_clusters": n_clusters,
        "num_images": n_imgs,
        "num_resamples": num_resamples,
        "num_permutations": num_permutations,
        "delta_mAP_50": _pack(obs_d50, boot_d50, perm_d50_ge),
        "delta_mAP_50_95": _pack(obs_d95, boot_d95, perm_d95_ge),
        "delta_f1": _pack(obs_df1, boot_df1, perm_df1_ge),
    }


def _raw_class_supports(coco_gt: COCO) -> dict[str, dict[str, int]]:
    """Compute exact per-class test supports at box, image, and physical board granularity."""
    img_to_board: dict[int, str] = {}
    for im in coco_gt.loadImgs(coco_gt.getImgIds()):
        bid, _ = parse_board_id(str(im["file_name"]))
        img_to_board[int(im["id"])] = bid

    boxes: dict[str, int] = dict.fromkeys(CLASS_NAMES, 0)
    imgs: dict[str, set[int]] = {c: set() for c in CLASS_NAMES}
    boards: dict[str, set[str]] = {c: set() for c in CLASS_NAMES}

    for ann in coco_gt.loadAnns(coco_gt.getAnnIds()):
        cname = ID_TO_CLASS[int(ann["category_id"])]
        iid = int(ann["image_id"])
        boxes[cname] += 1
        imgs[cname].add(iid)
        boards[cname].add(img_to_board[iid])

    return {c: {"n_boxes": boxes[c], "n_images": len(imgs[c]), "n_boards": len(boards[c])} for c in CLASS_NAMES}


def run_uncertainty_analysis(
    aggregated: dict[str, Any],
    results_dir: Path | str | None = None,
    ground_truth: Path | str | None = None,
    output_path: Path | str | None = None,
    num_resamples: int = BOOTSTRAP_NUM_RESAMPLES,
    num_permutations: int = PERMUTATION_NUM_RESAMPLES,
) -> dict[str, Any]:
    """Run paired board-cluster & image-level bootstrap comparisons for primary rankings and aug deltas."""
    resolved_results = Path(results_dir or S4_OUTPUT)
    gt_path = Path(ground_truth or (SPLIT_DATASET / TEST_SPLIT / "_annotations.coco.json"))
    resolved_out = Path(output_path or (S5_OUTPUT / UNCERTAINTY_FILENAME))

    if not gt_path.exists():
        raise FileNotFoundError(f"Test ground truth not found for uncertainty analysis: {gt_path}")
    coco_gt = COCO(str(gt_path))
    supports = _raw_class_supports(coco_gt)

    summary_rows: list[dict[str, Any]] = aggregated.get("summary_rows", aggregated.get("rows", []))
    per_seed_rows: list[dict[str, Any]] = aggregated.get("per_seed_rows", summary_rows)

    # Pick representative seed (first sorted seed, e.g. 42) for paired test-sample uncertainty
    # while multi-seed run-to-run variance is reported separately from summary_rows.
    available_seeds = sorted({int(r["seed"]) for r in per_seed_rows if r.get("seed") is not None})
    rep_seed = available_seeds[0] if available_seeds else None

    def _load_preds_and_thr(model: str, aug: str) -> tuple[list[dict[str, Any]], float]:
        sub_dir = (
            (resolved_results / model / aug / f"seed_{rep_seed}")
            if rep_seed is not None
            else (resolved_results / model / aug)
        )
        pred_path = sub_dir / "predictions.json"
        res_path = sub_dir / "results.json"
        if not pred_path.exists() or not res_path.exists():
            raise FileNotFoundError(f"Missing predictions/results for {model}/{aug} at {sub_dir}")
        preds = json.loads(pred_path.read_text(encoding="utf-8")).get("annotations", [])
        res = json.loads(res_path.read_text(encoding="utf-8"))
        thr = float(res.get("operating_threshold", res.get("val_calibrated_threshold", 0.5)))
        return preds, thr

    # 1. Augmentation vs. baseline comparisons within each model family
    aug_comparisons: list[dict[str, Any]] = []
    models_present = sorted({str(r["model"]) for r in summary_rows})
    for model in models_present:
        arms = sorted({str(r["augmentation"]) for r in summary_rows if r["model"] == model})
        if "baseline" not in arms:
            continue
        base_preds, base_thr = _load_preds_and_thr(model, "baseline")
        for aug in arms:
            if aug == "baseline":
                continue
            aug_preds, aug_thr = _load_preds_and_thr(model, aug)
            board_res = paired_cluster_bootstrap_and_permutation(
                coco_gt,
                aug_preds,
                base_preds,
                aug_thr,
                base_thr,
                cluster_level="board",
                num_resamples=num_resamples,
                num_permutations=num_permutations,
                seed=DEFAULT_SEED,
            )
            image_res = paired_cluster_bootstrap_and_permutation(
                coco_gt,
                aug_preds,
                base_preds,
                aug_thr,
                base_thr,
                cluster_level="image",
                num_resamples=num_resamples,
                num_permutations=num_permutations,
                seed=DEFAULT_SEED + 100,
            )
            aug_comparisons.append(
                {
                    "comparison": f"{model}:{aug} vs baseline",
                    "model": model,
                    "arm_a": aug,
                    "arm_b": "baseline",
                    "board_cluster": board_res,
                    "image_level": image_res,
                }
            )

    # Apply Holm-Bonferroni correction across augmentation comparisons
    if aug_comparisons:
        for metric_key in ("delta_mAP_50", "delta_mAP_50_95", "delta_f1"):
            for lvl in ("board_cluster", "image_level"):
                raw_p = [c[lvl][metric_key]["p_value"] for c in aug_comparisons]
                adj_p = holm_bonferroni(raw_p)
                for comp, ap in zip(aug_comparisons, adj_p, strict=True):
                    comp[lvl][metric_key]["p_value_holm"] = ap

    # 2. Pairwise best-of-paradigm comparisons
    best_by_model: dict[str, dict[str, Any]] = {}
    for model in models_present:
        cands = [r for r in summary_rows if r["model"] == model]
        best_by_model[model] = max(cands, key=lambda r: float(r["mAP_50"]))

    paradigm_comparisons: list[dict[str, Any]] = []
    for i, m_a in enumerate(models_present):
        for m_b in models_present[i + 1 :]:
            aug_a = str(best_by_model[m_a]["augmentation"])
            aug_b = str(best_by_model[m_b]["augmentation"])
            preds_a, thr_a = _load_preds_and_thr(m_a, aug_a)
            preds_b, thr_b = _load_preds_and_thr(m_b, aug_b)
            board_res = paired_cluster_bootstrap_and_permutation(
                coco_gt,
                preds_a,
                preds_b,
                thr_a,
                thr_b,
                cluster_level="board",
                num_resamples=num_resamples,
                num_permutations=num_permutations,
                seed=DEFAULT_SEED + 200,
            )
            image_res = paired_cluster_bootstrap_and_permutation(
                coco_gt,
                preds_a,
                preds_b,
                thr_a,
                thr_b,
                cluster_level="image",
                num_resamples=num_resamples,
                num_permutations=num_permutations,
                seed=DEFAULT_SEED + 300,
            )
            paradigm_comparisons.append(
                {
                    "comparison": f"{m_a}({aug_a}) vs {m_b}({aug_b})",
                    "model_a": m_a,
                    "aug_a": aug_a,
                    "model_b": m_b,
                    "aug_b": aug_b,
                    "board_cluster": board_res,
                    "image_level": image_res,
                }
            )

    if paradigm_comparisons:
        for metric_key in ("delta_mAP_50", "delta_mAP_50_95", "delta_f1"):
            for lvl in ("board_cluster", "image_level"):
                raw_p = [c[lvl][metric_key]["p_value"] for c in paradigm_comparisons]
                adj_p = holm_bonferroni(raw_p)
                for comp, ap in zip(paradigm_comparisons, adj_p, strict=True):
                    comp[lvl][metric_key]["p_value_holm"] = ap

    report: dict[str, Any] = {
        "note": (
            "Test-sample uncertainty (paired board-cluster and image-level bootstrap 95% CIs + "
            "Holm-Bonferroni paired permutation p-values) is reported distinctly from training "
            "run-to-run variability (mean +/- std across paired seeds)."
        ),
        "representative_seed_for_paired_test_uncertainty": rep_seed,
        "available_training_seeds": available_seeds,
        "raw_test_supports": supports,
        "augmentation_vs_baseline": aug_comparisons,
        "paradigm_pairwise": paradigm_comparisons,
    }

    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    logger.info(
        "uncertainty_analysis_complete",
        output=str(resolved_out),
        aug_comparisons=len(aug_comparisons),
        paradigm_comparisons=len(paradigm_comparisons),
    )
    return report
