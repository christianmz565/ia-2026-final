"""s3_train pipeline — multi-seed converged training across models and augmentation arms.

Standalone usage:
    uv run python -m src.s3_train.pipeline [--models rf_detr,cascade_rcnn,yolo26] [--seeds 42,43,44]
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import structlog

from src.caching import config_fingerprint, run_cached_step
from src.config import S3Config
from src.constants import AUGMENTED_DIR, S3_OUTPUT, SPLIT_DATASET
from src.s3_train.base import get_trainer, list_trainers
from src.s3_train.common import compute_step_matched_epochs, count_train_images
from src.utils import seed_all

logger = structlog.get_logger(__name__)


def run_pipeline(config: S3Config | None = None) -> None:
    """Train each configured (model, augmentation, seed) combination with step-matched budgets."""
    config = config or S3Config()
    models = config.models
    augments = config.augments
    seeds = config.seeds

    if not seeds:
        raise ValueError("S3Config.seeds must contain at least one seed")

    base_train_images = count_train_images(SPLIT_DATASET)

    logger.info(
        "s3_pipeline_start",
        models=models,
        augments=augments,
        seeds=seeds,
        match_optimizer_steps=config.match_optimizer_steps,
        base_train_images=base_train_images,
        available=list_trainers(),
    )

    for seed in seeds:
        for model_name in models:
            if not hasattr(config, model_name):
                raise AttributeError(f"S3Config has no model config section for {model_name!r}")
            model_config = getattr(config, model_name)

            for aug_name in augments:
                target_dir = S3_OUTPUT / model_name / aug_name / f"seed_{seed}"
                data_dir = SPLIT_DATASET if aug_name == "baseline" else AUGMENTED_DIR / aug_name
                arm_train_images = count_train_images(data_dir)

                exec_cfg = model_config.model_copy(deep=True)
                exec_cfg.data_dir = str(data_dir)
                exec_cfg.output_dir = str(target_dir)
                exec_cfg.seed = int(seed)

                if config.match_optimizer_steps and arm_train_images > base_train_images:
                    matched_epochs = compute_step_matched_epochs(
                        base_epochs=exec_cfg.epochs,
                        base_train_images=base_train_images,
                        arm_train_images=arm_train_images,
                    )
                    logger.info(
                        "optimizer_steps_matched",
                        model=model_name,
                        augment=aug_name,
                        seed=seed,
                        base_epochs=exec_cfg.epochs,
                        matched_epochs=matched_epochs,
                        base_train_images=base_train_images,
                        arm_train_images=arm_train_images,
                    )
                    exec_cfg.epochs = matched_epochs
                    exec_cfg.patience = min(exec_cfg.patience, matched_epochs)

                def _run_train(
                    name: str = model_name,
                    cfg: Any = exec_cfg,
                    run_seed: int = seed,
                ) -> Path:
                    seed_all(run_seed)
                    trainer = get_trainer(name)
                    return trainer.train(cfg)

                run_cached_step(
                    step_name=f"train_{model_name}_{aug_name}_seed{seed}",
                    target_path=target_dir / "summary_report.json",
                    fn=_run_train,
                    loader=lambda p: p.parent / "best.pt",
                    fingerprint=config_fingerprint(
                        {
                            "model": model_name,
                            "augment": aug_name,
                            "seed": seed,
                            "config": exec_cfg,
                            "data_dir": str(data_dir),
                        }
                    ),
                )

    logger.info("s3_pipeline_complete")


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=S3Config,
        run_fn=run_pipeline,
        description="s3_train pipeline",
        skip_fields=["yolo26", "cascade_rcnn", "rf_detr"],
    )
