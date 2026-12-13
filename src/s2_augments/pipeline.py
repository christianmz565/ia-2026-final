"""s2_augments pipeline — generates all configured offline augmented splits + summary accounting.

Standalone usage:
    uv run python -m src.s2_augments.pipeline
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import structlog

from src.caching import config_fingerprint, run_cached_step
from src.config import S2Config
from src.constants import (
    AUGMENTATION_STATS_FILENAME,
    AUGMENTATION_SUMMARY_FILENAME,
    AUGMENTED_DIR,
    CLASS_NAMES,
    DEFAULT_OFFLINE_AUGMENTS,
    S2_OUTPUT,
    SPLIT_DATASET,
    TEST_SPLIT,
    TRAIN_SPLIT,
    VALID_SPLIT,
)
from src.s1_prepare.convert_coco import convert_split
from src.s2_augments.base import get_augmentation, list_augmentations
from src.utils import find_image_label_pairs, read_yolo_labels

logger = structlog.get_logger(__name__)

STEPS = list(DEFAULT_OFFLINE_AUGMENTS)


def _baseline_stats(train_split_dir: Path) -> dict[str, Any]:
    """Compute baseline train-split image and per-class instance counts."""
    pairs = find_image_label_pairs(train_split_dir)
    counts = dict.fromkeys(CLASS_NAMES, 0)
    clean = 0
    for _, lbl_p in pairs:
        boxes = read_yolo_labels(lbl_p)
        if not boxes:
            clean += 1
        for b in boxes:
            counts[CLASS_NAMES[b.class_id]] += 1
    min_c = min(counts.values())
    return {
        "arm": "baseline",
        "compositing_operator": "none (framework defaults only)",
        "num_input_images": len(pairs),
        "num_output_images": len(pairs),
        "num_added_images": 0,
        "num_clean_images_pre": clean,
        "num_clean_images_post": clean,
        "total_instances_pre": sum(counts.values()),
        "total_instances_post": sum(counts.values()),
        "added_instances": 0,
        "imbalance_ratio_pre": round(max(counts.values()) / max(min_c, 1), 2),
        "imbalance_ratio_post": round(max(counts.values()) / max(min_c, 1), 2),
        "pre_class_counts": counts,
        "post_class_counts": counts,
    }


def run_pipeline(config: S2Config | None = None, force: bool = False) -> None:
    """Execute augmentation pipeline for all configured methods and write summary JSON."""
    config = config or S2Config()
    methods = config.augment.methods
    train_split_dir = SPLIT_DATASET / TRAIN_SPLIT

    logger.info("s2_pipeline_start", methods=methods, available=list_augmentations(), force=force)

    for method_name in methods:
        target_dir = AUGMENTED_DIR / method_name
        if not hasattr(config.augment, method_name):
            raise AttributeError(f"AugmentConfig has no configuration section for method {method_name!r}")
        method_cfg = getattr(config.augment, method_name)

        def _run_method(name: str = method_name, out_dir: Path = target_dir, cfg: Any = method_cfg) -> Path:
            augmentor = get_augmentation(name)
            logger.info("generating_augmented_split", method=name, output_dir=str(out_dir))
            augmentor.generate_dataset(
                input_dir=train_split_dir,
                output_dir=out_dir,
                config=cfg,
            )
            convert_split(out_dir, TRAIN_SPLIT)
            for split_name in (VALID_SPLIT, TEST_SPLIT):
                src_split = SPLIT_DATASET / split_name
                dst_split = out_dir / split_name
                if not src_split.exists():
                    raise FileNotFoundError(f"Expected split directory missing: {src_split}")
                if dst_split.exists():
                    shutil.rmtree(dst_split)
                shutil.copytree(src_split, dst_split)
            (out_dir / ".augmented").touch()
            logger.info("s2_step_complete", method=name, output_dir=str(out_dir))
            return out_dir

        run_cached_step(
            step_name=f"augment_{method_name}",
            target_path=target_dir / ".augmented",
            fn=_run_method,
            force=force,
            loader=lambda p: p.parent,
            fingerprint=config_fingerprint({"method": method_name, "config": method_cfg}),
        )

    summary: dict[str, Any] = {"baseline": _baseline_stats(train_split_dir)}
    for method_name in methods:
        stats_path = AUGMENTED_DIR / method_name / AUGMENTATION_STATS_FILENAME
        if not stats_path.exists():
            raise FileNotFoundError(f"Missing augmentation stats for {method_name!r}: {stats_path}")
        summary[method_name] = json.loads(stats_path.read_text(encoding="utf-8"))

    summary_path = S2_OUTPUT / AUGMENTATION_SUMMARY_FILENAME
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    logger.info("s2_pipeline_complete", summary=str(summary_path), arms=list(summary.keys()))


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=S2Config,
        run_fn=run_pipeline,
        description="s2_augments pipeline",
        skip_fields=["augment"],
    )
