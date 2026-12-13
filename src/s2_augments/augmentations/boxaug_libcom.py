"""Controlled BoxAug + PCT-Net Neural Harmonization arm using LibCom.

Consumes the exact same deterministic paste plan as ``boxaug_naive`` (identical crops,
scale/flip transforms, and non-overlapping coordinates) and applies LibCom's pretrained
``ImageHarmonizationModel(model_type="PCTNet")`` (Guerreiro et al., CVPR 2023) to every
pasted region. Fails fast on any harmonization error with zero fallback to Poisson cloning.
"""

from __future__ import annotations

import json
import shutil
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np
import structlog
from pydantic import BaseModel, Field

from src.constants import DEFAULT_SEED, HARMONIZATION_MANIFEST_FILENAME, SPLIT_DATASET
from src.s2_augments.augmentations.boxaug_common import (
    build_or_load_paste_plan,
    extract_and_transform_crop,
    write_augmentation_stats,
)
from src.s2_augments.base import Augmentor, register_augmentation
from src.utils import (
    BBox,
    find_image_label_pairs,
    get_default_device,
    read_image,
    read_yolo_labels,
    write_image,
    write_yolo_labels,
)

logger = structlog.get_logger(__name__)


class BoxAugPctNetConfig(BaseModel):
    """Configuration for controlled BoxAug with LibCom neural harmonization."""

    target_ratio: float = Field(default=1 / 3, description="Target minority-to-majority ratio")
    max_location_attempts: int = Field(default=50, description="Max spatial placement retries to prevent overlaps")
    seed: int = Field(default=DEFAULT_SEED, description="Seed for the shared deterministic BoxAug paste plan")
    harmonization_model: Literal["PCTNet", "LBM"] = Field(
        default="PCTNet",
        description="LibCom neural harmonization backbone ('PCTNet' per Guerreiro et al., CVPR 2023)",
    )
    device: str = Field(
        default_factory=get_default_device,
        description="Target device for LibCom neural harmonization (e.g. 'cuda:0' or 'cpu')",
    )
    paste_plan_path: str = Field(default="", description="Optional explicit path for the shared paste plan JSON")


class BoxAugPctNetAugmentor(Augmentor):
    """BoxAug arm with strict fail-fast PCT-Net neural harmonization via LibCom."""

    name: str = "boxaug_pctnet"

    def __init__(self, device: str | None = None, harmonizer: Any | None = None) -> None:
        self._harmonizer: Any = harmonizer
        self._harmonizer_key: tuple[str, str] | None = None
        self.device = device

    @staticmethod
    def _parse_libcom_device(device: Any) -> Any:
        if isinstance(device, str) and ":" in device and device.split(":")[-1].isdigit():
            return int(device.split(":")[-1])
        return device

    def _get_harmonizer(self, model_type: str, device: str) -> Any:
        """Load LibCom ImageHarmonizationModel; fail fast without fallback on any error."""
        if self._harmonizer is not None and self._harmonizer_key is None:
            return self._harmonizer
        key = (model_type, device)
        if self._harmonizer is None or self._harmonizer_key != key:
            try:
                from libcom.image_harmonization import ImageHarmonizationModel

                dev_arg = self._parse_libcom_device(device)
                logger.info("loading_libcom_harmonization_model", model_type=model_type, device=device)
                self._harmonizer = ImageHarmonizationModel(device=dev_arg, model_type=model_type)
                self._harmonizer_key = key
            except Exception as err:
                raise RuntimeError(
                    f"Failed to load LibCom ImageHarmonizationModel(model_type={model_type!r}, device={device!r}); "
                    "silent fallback to Poisson blending is forbidden."
                ) from err
        return self._harmonizer

    def apply(
        self,
        image: np.ndarray,
        bboxes: list[BBox],
        config: Any = None,
    ) -> tuple[np.ndarray, list[BBox]]:
        """Single-image apply is unsupported; BoxAug operates at dataset level."""
        raise NotImplementedError("BoxAugPctNetAugmentor requires dataset-level generate_dataset()")

    def _harmonize_crop(
        self,
        bg_img: np.ndarray,
        fg_crop: np.ndarray,
        bbox_xyxy: tuple[int, int, int, int],
        harmonizer: Any,
    ) -> np.ndarray:
        """Composite foreground crop into ``bg_img`` and harmonize strictly via PCT-Net."""
        x1, y1, x2, y2 = bbox_xyxy
        bw, bh = x2 - x1, y2 - y1
        if bw <= 0 or bh <= 0:
            raise ValueError(f"Cannot harmonize degenerate crop of size {(bw, bh)}")

        fg_resized = cv2.resize(fg_crop, (bw, bh), interpolation=cv2.INTER_LINEAR)
        comp_img = bg_img.copy()
        comp_img[y1:y2, x1:x2] = fg_resized

        comp_mask = np.zeros(bg_img.shape[:2], dtype=np.uint8)
        comp_mask[y1:y2, x1:x2] = 255

        try:
            harmonized = harmonizer(comp_img, comp_mask)
        except Exception as err:
            raise RuntimeError(
                f"LibCom neural harmonization failed for bbox {bbox_xyxy}; fallback is forbidden."
            ) from err

        if not isinstance(harmonized, np.ndarray) or harmonized.shape != bg_img.shape:
            raise RuntimeError(
                f"LibCom neural harmonization returned invalid image shape: "
                f"expected {bg_img.shape}, got {getattr(harmonized, 'shape', type(harmonized))}"
            )
        return harmonized

    def generate_dataset(
        self,
        input_dir: Path | str | None = None,
        output_dir: Path | str | None = None,
        config: Any = None,
    ) -> Path:
        """Generate balanced dataset split via shared paste plan + PCT-Net neural harmonization."""
        if config is not None and not isinstance(config, BoxAugPctNetConfig):
            raise TypeError(f"BoxAugPctNetConfig expected, got {type(config).__name__}")
        cfg = config if isinstance(config, BoxAugPctNetConfig) else BoxAugPctNetConfig()
        device = cfg.device or self.device or get_default_device()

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

        harmonizer = self._get_harmonizer(model_type=cfg.harmonization_model, device=device)
        start_time = time.perf_counter()

        ops_by_target: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for op in plan["operations"]:
            ops_by_target[op["target_image_name"]].append(op)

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
                img = self._harmonize_crop(img, transformed, (x1, y1, x2, y2), harmonizer)
                curr_boxes.append(BBox.from_xyxy(x1, y1, x2, y2, img_w, img_h, class_id=int(op["class_id"])))

            write_image(out_img_dir / target_name, img)
            write_yolo_labels(out_lbl_dir / (Path(target_name).stem + ".txt"), curr_boxes)
            modified_images.append(target_name)

        elapsed_sec = round(time.perf_counter() - start_time, 2)
        manifest = {
            "model_type": cfg.harmonization_model,
            "device": device,
            "total_paste_operations": len(plan["operations"]),
            "modified_images": len(modified_images),
            "degraded_images": 0,
            "elapsed_seconds": elapsed_sec,
            "ms_per_operation": round(1000.0 * elapsed_sec / max(len(plan["operations"]), 1), 2),
        }
        manifest_path = target_dir / HARMONIZATION_MANIFEST_FILENAME
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        write_augmentation_stats(
            arm_name=self.name,
            input_dir=src_dir,
            output_dir=target_dir,
            extra={
                "compositing_operator": f"libcom_neural_harmonization:{cfg.harmonization_model}",
                "total_paste_operations": len(plan["operations"]),
                "modified_image_count": len(modified_images),
                "degraded_images": 0,
                "elapsed_seconds": elapsed_sec,
                "sample_modified_images": sorted(modified_images)[:16],
            },
        )
        logger.info("boxaug_pctnet_complete", **manifest)
        return target_dir


register_augmentation("boxaug_pctnet", BoxAugPctNetAugmentor)
