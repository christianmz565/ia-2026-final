"""Shared deterministic paste-plan builder and augmentation accounting for controlled BoxAug arms.

Both ``boxaug_naive`` (direct pixel pasting) and ``boxaug_pctnet`` (PCT-Net neural harmonization)
consume the exact same serialized paste plan—identical source crops, geometric transforms, and
non-overlapping placement coordinates—isolating compositing harmonization as the sole variable.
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
    AUGMENTATION_STATS_FILENAME,
    CLASS_NAMES,
    DEFAULT_SEED,
    ID_TO_CLASS,
    NUM_CLASSES,
    PASTE_PLAN_FILENAME,
    S2_OUTPUT,
)
from src.s2_augments.base import CLASS_SPATIAL_PRIORS, check_overlap
from src.utils import BBox, find_image_label_pairs, read_image, read_yolo_labels

logger = structlog.get_logger(__name__)


def _sample_spatial_location_rng(
    rng: np.random.Generator,
    class_name: str,
    bbox_w: float,
    bbox_h: float,
) -> tuple[float, float]:
    """Deterministically sample a valid (cx, cy) respecting class spatial priors."""
    if class_name not in CLASS_SPATIAL_PRIORS:
        raise KeyError(f"Missing spatial prior for class {class_name!r}")
    prior = CLASS_SPATIAL_PRIORS[class_name]
    cx_ranges: list[tuple[float, float]] = prior["cx_ranges"]
    range_idx = int(rng.integers(0, len(cx_ranges)))
    cx_min, cx_max = cx_ranges[range_idx]
    half_w = bbox_w / 2.0
    half_h = bbox_h / 2.0

    margin_w = half_w + 0.005
    margin_h = half_h + 0.005

    cx_low = max(margin_w, cx_min)
    cx_high = min(1.0 - margin_w, cx_max)
    if cx_low >= cx_high:
        valid_min = min(margin_w, 1.0 - margin_w)
        valid_max = max(margin_w, 1.0 - margin_w)
        cx = 0.5 if valid_min >= valid_max else float(rng.uniform(valid_min, valid_max))
    else:
        cx = float(rng.uniform(cx_low, cx_high))

    cy_min, cy_max = prior["cy_range"]
    cy_low = max(margin_h, cy_min)
    cy_high = min(1.0 - margin_h, cy_max)
    if cy_low >= cy_high:
        valid_min = min(margin_h, 1.0 - margin_h)
        valid_max = max(margin_h, 1.0 - margin_h)
        cy = 0.5 if valid_min >= valid_max else float(rng.uniform(valid_min, valid_max))
    else:
        cy = float(rng.uniform(cy_low, cy_high))

    cx = float(np.clip(cx, half_w, max(half_w, 1.0 - half_w)))
    cy = float(np.clip(cy, half_h, max(half_h, 1.0 - half_h)))
    return cx, cy


def extract_and_transform_crop(
    source_img: np.ndarray,
    source_bbox: BBox,
    scale_factor: float,
    h_flip: bool,
    v_flip: bool,
) -> np.ndarray:
    """Extract a defect crop and apply deterministic geometric transforms (scale + flips)."""
    img_h, img_w = source_img.shape[:2]
    x1, y1, x2, y2 = source_bbox.to_xyxy(img_w, img_h)
    crop = source_img[y1:y2, x1:x2].copy()
    if crop.shape[0] < 4 or crop.shape[1] < 4:
        raise ValueError(f"Degenerate source crop shape {crop.shape} from box {source_bbox}")

    new_w = max(4, int(round(crop.shape[1] * scale_factor)))
    new_h = max(4, int(round(crop.shape[0] * scale_factor)))
    transformed = cv2.resize(crop, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
    if h_flip:
        transformed = cv2.flip(transformed, 1)
    if v_flip:
        transformed = cv2.flip(transformed, 0)
    return transformed


def build_or_load_paste_plan(
    src_dir: Path,
    target_ratio: float,
    max_location_attempts: int,
    seed: int = DEFAULT_SEED,
    plan_path: Path | None = None,
) -> dict[str, Any]:
    """Build or reuse a deterministic BoxAug paste plan for ``src_dir``.

    Reuses an existing plan on disk only when its ``meta`` matches ``src_dir``,
    ``target_ratio``, ``max_location_attempts``, ``seed``, and input image count.
    """
    pairs = find_image_label_pairs(src_dir)
    if not pairs:
        raise FileNotFoundError(f"No image/label pairs found in {src_dir}")

    resolved_plan_path = plan_path or (S2_OUTPUT / PASTE_PLAN_FILENAME)
    expected_meta = {
        "src_dir": str(src_dir.resolve()),
        "num_source_images": len(pairs),
        "target_ratio": round(float(target_ratio), 6),
        "max_location_attempts": int(max_location_attempts),
        "seed": int(seed),
    }

    if resolved_plan_path.exists():
        existing = json.loads(resolved_plan_path.read_text(encoding="utf-8"))
        if existing.get("meta") == expected_meta:
            logger.info(
                "boxaug_paste_plan_reused",
                plan_path=str(resolved_plan_path),
                total_operations=len(existing["operations"]),
            )
            return existing

    rng = np.random.default_rng(seed * 31 + 17)

    # Catalog image shapes, initial boxes, and valid crop bank entries
    image_dims: dict[str, tuple[int, int]] = {}
    working_boxes: dict[str, list[BBox]] = {}
    instance_bank: dict[int, list[dict[str, Any]]] = defaultdict(list)
    class_counts: dict[int, int] = dict.fromkeys(range(NUM_CLASSES), 0)

    for img_p, lbl_p in pairs:
        img = read_image(img_p)
        img_h, img_w = img.shape[:2]
        image_dims[img_p.name] = (img_h, img_w)
        bboxes = read_yolo_labels(lbl_p)
        working_boxes[img_p.name] = list(bboxes)
        for box_idx, box in enumerate(bboxes):
            if not 0 <= box.class_id < NUM_CLASSES:
                raise ValueError(f"Unknown class_id {box.class_id} in {lbl_p}")
            class_counts[box.class_id] += 1
            x1, y1, x2, y2 = box.to_xyxy(img_w, img_h)
            crop_w, crop_h = x2 - x1, y2 - y1
            if crop_h >= 4 and crop_w >= 4:
                instance_bank[box.class_id].append(
                    {
                        "source_image_name": img_p.name,
                        "source_box_idx": box_idx,
                        "crop_w": crop_w,
                        "crop_h": crop_h,
                    }
                )

    majority_count = max(class_counts.values())
    if majority_count <= 0:
        raise ValueError(f"No bounding boxes found in {src_dir}")
    target_count = int(round(majority_count * target_ratio))

    initial_counts = {ID_TO_CLASS[cid]: int(cnt) for cid, cnt in class_counts.items()}
    operations: list[dict[str, Any]] = []

    for class_id in range(NUM_CLASSES):
        cls_name = ID_TO_CLASS[class_id]
        current = class_counts[class_id]
        if current >= target_count:
            continue
        bank = instance_bank[class_id]
        if not bank:
            raise ValueError(f"Class {cls_name!r} has zero crops >=4px in {src_dir}; cannot augment")

        needed = target_count - current
        produced = 0
        pair_idx = 0
        pair_tries = 0
        max_pair_tries = max(needed * max_location_attempts, 1)

        while produced < needed:
            if pair_tries >= max_pair_tries:
                raise RuntimeError(
                    f"Shared BoxAug paste plan failed to place {needed - produced} remaining instances "
                    f"for class {cls_name!r} after {pair_tries} pair tries"
                )
            img_p, _ = pairs[pair_idx % len(pairs)]
            pair_idx += 1
            pair_tries += 1

            img_h, img_w = image_dims[img_p.name]
            curr_boxes = working_boxes[img_p.name]

            bank_entry = bank[int(rng.integers(0, len(bank)))]
            scale_factor = float(rng.uniform(0.8, 1.2))
            h_flip = bool(rng.random() < 0.5)
            v_flip = bool(rng.random() < 0.5)

            tc_w = max(4, int(round(bank_entry["crop_w"] * scale_factor)))
            tc_h = max(4, int(round(bank_entry["crop_h"] * scale_factor)))
            box_w_norm = min(0.95, tc_w / img_w)
            box_h_norm = min(0.95, tc_h / img_h)

            placed = False
            for _ in range(max_location_attempts):
                cx, cy = _sample_spatial_location_rng(rng, cls_name, box_w_norm, box_h_norm)
                candidate = BBox(class_id=class_id, cx=cx, cy=cy, w=box_w_norm, h=box_h_norm)
                if any(check_overlap(candidate, existing) for existing in curr_boxes):
                    continue
                x1, y1, x2, y2 = candidate.to_xyxy(img_w, img_h)
                pw, ph = x2 - x1, y2 - y1
                if pw < 4 or ph < 4:
                    continue
                actual_box = BBox.from_xyxy(x1, y1, x2, y2, img_w, img_h, class_id=class_id)
                curr_boxes.append(actual_box)
                operations.append(
                    {
                        "op_id": len(operations),
                        "target_image_name": img_p.name,
                        "source_image_name": bank_entry["source_image_name"],
                        "source_box_idx": int(bank_entry["source_box_idx"]),
                        "class_id": int(class_id),
                        "class_name": cls_name,
                        "scale_factor": round(scale_factor, 6),
                        "h_flip": h_flip,
                        "v_flip": v_flip,
                        "paste_xyxy": [int(x1), int(y1), int(x2), int(y2)],
                    }
                )
                class_counts[class_id] += 1
                produced += 1
                placed = True
                break

            if not placed:
                continue

    final_counts = {ID_TO_CLASS[cid]: int(cnt) for cid, cnt in class_counts.items()}
    plan: dict[str, Any] = {
        "meta": expected_meta,
        "majority_count": int(majority_count),
        "target_per_minority": int(target_count),
        "initial_counts": initial_counts,
        "final_counts": final_counts,
        "total_operations": len(operations),
        "operations": operations,
    }
    resolved_plan_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    logger.info(
        "boxaug_paste_plan_created",
        plan_path=str(resolved_plan_path),
        total_operations=len(operations),
        target_per_minority=target_count,
    )
    return plan


def write_augmentation_stats(
    arm_name: str,
    input_dir: Path,
    output_dir: Path,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute and write standardized per-arm image and per-class instance counts."""
    pre_pairs = find_image_label_pairs(input_dir)
    post_pairs = find_image_label_pairs(output_dir / "train")

    def _summarize(pairs: list[tuple[Path, Path]]) -> tuple[int, int, dict[str, int]]:
        counts = dict.fromkeys(CLASS_NAMES, 0)
        clean = 0
        for _, lbl_p in pairs:
            boxes = read_yolo_labels(lbl_p)
            if not boxes:
                clean += 1
            for b in boxes:
                counts[CLASS_NAMES[b.class_id]] += 1
        return len(pairs), clean, counts

    pre_imgs, pre_clean, pre_counts = _summarize(pre_pairs)
    post_imgs, post_clean, post_counts = _summarize(post_pairs)

    pre_min = min(pre_counts.values())
    post_min = min(post_counts.values())
    stats: dict[str, Any] = {
        "arm": arm_name,
        "num_input_images": pre_imgs,
        "num_output_images": post_imgs,
        "num_added_images": post_imgs - pre_imgs,
        "num_clean_images_pre": pre_clean,
        "num_clean_images_post": post_clean,
        "total_instances_pre": sum(pre_counts.values()),
        "total_instances_post": sum(post_counts.values()),
        "added_instances": sum(post_counts.values()) - sum(pre_counts.values()),
        "imbalance_ratio_pre": round(max(pre_counts.values()) / max(pre_min, 1), 2),
        "imbalance_ratio_post": round(max(post_counts.values()) / max(post_min, 1), 2),
        "pre_class_counts": pre_counts,
        "post_class_counts": post_counts,
    }
    if extra:
        stats.update(extra)

    stats_path = output_dir / AUGMENTATION_STATS_FILENAME
    stats_path.write_text(json.dumps(stats, indent=2), encoding="utf-8")
    logger.info(
        "augmentation_stats_written",
        arm=arm_name,
        output=str(stats_path),
        images=post_imgs,
        instances=stats["total_instances_post"],
    )
    return stats
