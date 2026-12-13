"""Controlled BoxAug Naive Paste arm using the shared deterministic paste plan.

Applies clean geometric crop transforms (scale jitter 0.8-1.2, horizontal/vertical flips)
and direct pixel pasting at identical coordinates to ``boxaug_pctnet``, isolating the
effect of compositing harmonization without confounding pixel-noise perturbations.
"""

from __future__ import annotations

import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import structlog
from pydantic import BaseModel, Field

from src.constants import DEFAULT_SEED, SPLIT_DATASET
from src.s2_augments.augmentations.boxaug_common import (
    build_or_load_paste_plan,
    extract_and_transform_crop,
    write_augmentation_stats,
)
from src.s2_augments.base import Augmentor, register_augmentation
from src.utils import BBox, find_image_label_pairs, read_image, read_yolo_labels, write_image, write_yolo_labels

logger = structlog.get_logger(__name__)


class BoxAugNaiveConfig(BaseModel):
    """Configuration for the controlled BoxAug direct-paste arm."""

    target_ratio: float = Field(default=1 / 3, description="Target minority-to-majority ratio")
    max_location_attempts: int = Field(default=50, description="Max spatial placement retries to prevent overlaps")
    seed: int = Field(default=DEFAULT_SEED, description="Seed for the shared deterministic BoxAug paste plan")
    paste_plan_path: str = Field(default="", description="Optional explicit path for the shared paste plan JSON")


class BoxAugNaiveAugmentor(Augmentor):
    """BoxAug direct pixel-paste arm backed by the shared deterministic paste plan."""

    name: str = "boxaug_naive"

    def apply(
        self,
        image: np.ndarray,
        bboxes: list[BBox],
        config: Any = None,
    ) -> tuple[np.ndarray, list[BBox]]:
        """Single-image apply is unsupported; BoxAug operates at dataset level."""
        raise NotImplementedError("BoxAugNaiveAugmentor requires dataset-level generate_dataset()")

    def generate_dataset(
        self,
        input_dir: Path | str | None = None,
        output_dir: Path | str | None = None,
        config: Any = None,
    ) -> Path:
        """Generate balanced dataset split via direct pixel pasting on the shared paste plan."""
        if config is not None and not isinstance(config, BoxAugNaiveConfig):
            raise TypeError(f"BoxAugNaiveConfig expected, got {type(config).__name__}")
        cfg = config if isinstance(config, BoxAugNaiveConfig) else BoxAugNaiveConfig()

        src_dir = Path(input_dir or (SPLIT_DATASET / "train"))
        if output_dir is None:
            raise ValueError("output_dir must be provided")
        target_dir = Path(output_dir)

        out_img_dir = target_dir / "train" / "images"
        out_lbl_dir = target_dir / "train" / "labels"
        for stale_dir in (out_img_dir, out_lbl_dir):
            if stale_dir.exists():
                shutil.rmtree(stale_dir)
            stale_dir.mkdir(parents=True, exist_ok=True)

        pairs = find_image_label_pairs(src_dir)
        if not pairs:
            raise FileNotFoundError(f"No image/label pairs found in {src_dir}")

        pair_by_name = {img_p.name: (img_p, lbl_p) for img_p, lbl_p in pairs}
        for img_p, lbl_p in pairs:
            shutil.copy2(img_p, out_img_dir / img_p.name)
            shutil.copy2(lbl_p, out_lbl_dir / lbl_p.name)

        plan_path = Path(cfg.paste_plan_path) if cfg.paste_plan_path else None
        plan = build_or_load_paste_plan(
            src_dir=src_dir,
            target_ratio=cfg.target_ratio,
            max_location_attempts=cfg.max_location_attempts,
            seed=cfg.seed,
            plan_path=plan_path,
        )

        ops_by_target: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for op in plan["operations"]:
            ops_by_target[op["target_image_name"]].append(op)

        # Cache decoded source images & labels referenced by crops to avoid repeated disk reads
        source_cache: dict[str, tuple[np.ndarray, list[BBox]]] = {}

        def _get_source(name: str) -> tuple[np.ndarray, list[BBox]]:
            if name not in source_cache:
                s_img_p, s_lbl_p = pair_by_name[name]
                source_cache[name] = (read_image(s_img_p), read_yolo_labels(s_lbl_p))
            return source_cache[name]

        modified_images: list[str] = []
        for target_name, ops in ops_by_target.items():
            t_img_p, t_lbl_p = pair_by_name[target_name]
            img = read_image(t_img_p)
            img_h, img_w = img.shape[:2]
            curr_boxes = read_yolo_labels(t_lbl_p)

            for op in ops:
                src_img, src_boxes = _get_source(op["source_image_name"])
                transformed = extract_and_transform_crop(
                    source_img=src_img,
                    source_bbox=src_boxes[int(op["source_box_idx"])],
                    scale_factor=float(op["scale_factor"]),
                    h_flip=bool(op["h_flip"]),
                    v_flip=bool(op["v_flip"]),
                )
                x1, y1, x2, y2 = (int(v) for v in op["paste_xyxy"])
                pw, ph = x2 - x1, y2 - y1
                if pw <= 0 or ph <= 0:
                    raise ValueError(f"Degenerate paste coordinates {op['paste_xyxy']} for {target_name}")
                img[y1:y2, x1:x2] = cv2.resize(transformed, (pw, ph), interpolation=cv2.INTER_LINEAR)
                curr_boxes.append(BBox.from_xyxy(x1, y1, x2, y2, img_w, img_h, class_id=int(op["class_id"])))

            write_image(out_img_dir / target_name, img)
            write_yolo_labels(out_lbl_dir / (Path(target_name).stem + ".txt"), curr_boxes)
            modified_images.append(target_name)

        write_augmentation_stats(
            arm_name=self.name,
            input_dir=src_dir,
            output_dir=target_dir,
            extra={
                "compositing_operator": "direct_pixel_paste",
                "total_paste_operations": len(plan["operations"]),
                "modified_image_count": len(modified_images),
                "sample_modified_images": sorted(modified_images)[:16],
            },
        )
        logger.info(
            "boxaug_naive_complete",
            total_paste_operations=len(plan["operations"]),
            modified_images=len(modified_images),
        )
        return target_dir


register_augmentation("boxaug_naive", BoxAugNaiveAugmentor)
