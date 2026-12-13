"""s1_prepare pipeline — download -> preprocess -> explore -> board-grouped split -> COCO -> class weights -> audit.

Standalone usage:
    uv run python -m src.s1_prepare.pipeline [--log-level INFO]
"""

from __future__ import annotations

import structlog

from src.caching import run_cached_step
from src.config import S1Config
from src.constants import (
    CLASS_WEIGHTS_FILENAME,
    LEAKAGE_AUDIT_FILENAME,
    PROCESSED_DATASET,
    RAW_DATASET,
    S1_OUTPUT,
    SPLIT_DATASET,
    SPLIT_MANIFEST_FILENAME,
    TRAIN_SPLIT,
)
from src.s1_prepare.audit import audit_splits
from src.s1_prepare.class_weights import compute_class_weights
from src.s1_prepare.convert_coco import convert_coco_dataset
from src.s1_prepare.download import download_dataset
from src.s1_prepare.explore import explore_dataset
from src.s1_prepare.preprocess import preprocess_dataset
from src.s1_prepare.split import split_dataset

logger = structlog.get_logger(__name__)

STEPS = ["download", "preprocess", "explore", "split", "convert_coco", "class_weights", "audit"]


def run_pipeline(config: S1Config | None = None, force: bool = False) -> None:
    """Execute the full s1_prepare pipeline."""
    config = config or S1Config()
    logger.info("s1_pipeline_start", force=force)

    run_cached_step(
        step_name="s1_download",
        target_path=RAW_DATASET,
        fn=lambda: download_dataset(config.download),
        force=config.download.force_redownload or force,
    )

    run_cached_step(
        step_name="s1_preprocess",
        target_path=PROCESSED_DATASET,
        fn=lambda: preprocess_dataset(config.preprocess, force=force),
        force=force,
    )

    run_cached_step(
        step_name="s1_explore",
        target_path=S1_OUTPUT / "explore_stats.json",
        fn=lambda: explore_dataset(PROCESSED_DATASET),
        force=force,
    )

    run_cached_step(
        step_name="s1_split",
        target_path=SPLIT_DATASET / SPLIT_MANIFEST_FILENAME,
        fn=lambda: split_dataset(config.split, input_dir=PROCESSED_DATASET, force=force),
        force=force,
    )

    run_cached_step(
        step_name="s1_convert_coco",
        target_path=SPLIT_DATASET / TRAIN_SPLIT / "_annotations.coco.json",
        fn=lambda: convert_coco_dataset(),
        force=force,
    )

    run_cached_step(
        step_name="s1_class_weights",
        target_path=SPLIT_DATASET / CLASS_WEIGHTS_FILENAME,
        fn=lambda: compute_class_weights(SPLIT_DATASET, split=TRAIN_SPLIT),
        force=force,
    )

    run_cached_step(
        step_name="s1_audit",
        target_path=SPLIT_DATASET / LEAKAGE_AUDIT_FILENAME,
        fn=lambda: audit_splits(SPLIT_DATASET, enforce_zero_leakage=True),
        force=force,
    )

    logger.info("s1_pipeline_complete")


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=S1Config,
        run_fn=run_pipeline,
        description="s1_prepare pipeline",
        skip_fields=[],
    )
