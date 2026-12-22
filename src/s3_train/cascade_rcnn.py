"""Cascade R-CNN training wrapper using MMDetection.

Supports automatic mixed precision (AMP FP16), explicit multi-seed training,
converged 2x scheduling (24 epochs), train-only effective-number class weights,
and standardized provenance reporting.

Standalone usage:
    uv run python -m src.s3_train.cascade_rcnn [--data-dir PATH] [--epochs 24]
"""

from __future__ import annotations

import math
import pathlib
import time
from pathlib import Path
from typing import Any

import structlog
from mmengine.config import Config
from mmengine.hooks import Hook
from mmengine.runner import Runner

from src.caching import config_fingerprint, run_cached_step
from src.config import CascadeRCNNConfig
from src.constants import (
    CLASS_NAMES,
    DEFAULT_EARLY_STOP_MIN_DELTA,
    S3_OUTPUT,
    SPLIT_DATASET,
)
from src.s1_prepare.class_weights import load_train_class_weights
from src.s1_prepare.convert_coco import convert_split
from src.s3_train.base import register_trainer
from src.s3_train.common import (
    count_train_images,
    create_epoch_pbar,
    format_per_class_map,
    save_epoch_history,
    save_summary_reports,
    setup_training_output_dir,
)
from src.utils import configure_torch_backend, seed_all

logger = structlog.get_logger(__name__)

CASCADE_FRAMEWORK_ONLINE_AUGMENTS: list[str] = [
    "RandomFlip(prob=0.5, direction=horizontal)",
]


def _ensure_mmdet_setup() -> None:
    import mmcv

    if getattr(mmcv, "__version__", "") >= "2.2.0":
        mmcv.__version__ = "2.1.0"
    from mmdet.utils import register_all_modules

    register_all_modules()


class EpochMetricsHook(Hook):
    """Module-level MMEngine hook to record epoch-level metrics and timing."""

    def __init__(
        self,
        out_dir: Path,
        history: list[dict[str, Any]],
        shared_state: dict[str, Any],
        pbar: Any,
    ) -> None:
        self.out_dir = out_dir
        self.history = history
        self.shared_state = shared_state
        self.pbar = pbar

    def after_val_epoch(self, runner: Runner, metrics: dict[str, float] | None = None) -> None:
        now = time.time()
        epoch_duration = round(now - self.shared_state["epoch_start_time"], 2)
        self.shared_state["epoch_start_time"] = now

        epoch = len(self.history) + 1
        if metrics is None:
            raise ValueError("EpochMetricsHook received no validation metrics")

        try:
            mAP_50 = float(metrics["coco/bbox_mAP_50"])
            mAP_50_95 = float(metrics["coco/bbox_mAP"])
        except KeyError as err:
            raise ValueError(f"EpochMetricsHook is missing expected validation metric: {err}") from err

        train_loss = float(runner.message_hub.get_scalar("train/loss").current())

        raw_per_class: dict[str, float] = {}
        missing_classes: list[str] = []
        for name in CLASS_NAMES:
            if f"coco/{name}_precision" in metrics:
                val = metrics[f"coco/{name}_precision"]
            elif f"coco/bbox_mAP_{name}" in metrics:
                val = metrics[f"coco/bbox_mAP_{name}"]
            else:
                missing_classes.append(name)
                continue
            if isinstance(val, (int, float)) and not math.isnan(val):
                raw_per_class[name] = float(val)
            else:
                missing_classes.append(name)
        if missing_classes:
            raise ValueError(f"EpochMetricsHook is missing per-class metrics for: {missing_classes}")

        val_per_class = format_per_class_map(raw_per_class)

        epoch_data = {
            "epoch": epoch,
            "epoch_time_sec": epoch_duration,
            "train_loss": round(train_loss, 4),
            "val_loss": None,
            "val_mAP_50": round(mAP_50, 4),
            "val_mAP_50_95": round(mAP_50_95, 4),
            "val_per_class_mAP": val_per_class,
        }
        self.history.append(epoch_data)
        save_epoch_history(self.out_dir, self.history)

        self.pbar.set_postfix(
            {
                "mAP50": f"{mAP_50:.3f}",
                "mAP50-95": f"{mAP_50_95:.3f}",
                "time_s": f"{epoch_duration:.1f}",
            }
        )
        self.pbar.update(1)


def _get_cascade_rcnn_default_config() -> Path:
    """Locate default Cascade R-CNN configuration file inside installed mmdet package."""
    _ensure_mmdet_setup()
    import mmdet

    assert mmdet.__file__ is not None, "mmdet package has no __file__"
    pkg_path = pathlib.Path(mmdet.__file__).parent
    cfg_file = pkg_path / ".mim" / "configs" / "cascade_rcnn" / "cascade-rcnn_r50_fpn_1x_coco.py"
    if not cfg_file.exists():
        matches = list(pkg_path.rglob("cascade-rcnn_r50_fpn_1x_coco.py"))
        if matches:
            return matches[0]
        raise FileNotFoundError("Could not locate default Cascade R-CNN config file in mmdetection package.")
    return cfg_file


def _compute_multistep_milestones(epochs: int) -> list[int]:
    """Compute strictly increasing MultiStepLR milestones scaled to ``epochs``."""
    if epochs <= 2:
        return [epochs]
    step_1 = max(1, min(epochs - 2, int(round(epochs * (16 / 24)))))
    step_2 = max(step_1 + 1, min(epochs - 1, int(round(epochs * (22 / 24)))))
    return [step_1, step_2]


class CascadeRCNNTrainer:
    """Train Cascade R-CNN model via MMDetection API with AMP and standardized reporting."""

    name = "cascade_rcnn"

    def __init__(self, config: CascadeRCNNConfig | None = None) -> None:
        self.config = config or CascadeRCNNConfig()

    def train(self, config: CascadeRCNNConfig | None = None, force: bool = False) -> Path:
        """Train Cascade R-CNN model and save standardized outputs."""
        _ensure_mmdet_setup()
        configure_torch_backend()
        config = config or self.config
        seed_all(config.seed)

        data_dir = Path(config.data_dir) if config.data_dir else SPLIT_DATASET
        output_dir = Path(config.output_dir) if config.output_dir else S3_OUTPUT / "cascade_rcnn"

        convert_split(data_dir, "train")
        convert_split(data_dir, "valid")

        def _do_train() -> Path:
            out_dir, _ = setup_training_output_dir(output_dir)
            val_coco = data_dir / "valid" / "_annotations.coco.json"
            train_image_count = count_train_images(data_dir)
            class_weights = load_train_class_weights(SPLIT_DATASET)

            logger.info(
                "cascade_rcnn_train_start",
                data_dir=str(data_dir),
                output_dir=str(out_dir),
                epochs=config.epochs,
                batch_size=config.batch_size,
                lr=config.lr,
                seed=config.seed,
                num_workers=config.num_workers,
                device=config.device,
                amp=True,
            )

            start_time = time.time()
            history: list[dict[str, Any]] = []
            pbar = create_epoch_pbar(config.epochs, "Cascade R-CNN")
            shared_state: dict[str, Any] = {"epoch_start_time": time.time()}

            if config.config_file and Path(config.config_file).exists():
                cfg_path = Path(config.config_file)
            else:
                cfg_path = _get_cascade_rcnn_default_config()

            cfg = Config.fromfile(str(cfg_path))
            cfg.randomness = {"seed": int(config.seed), "deterministic": False}

            num_classes = len(CLASS_NAMES)
            full_class_weights = list(class_weights) + [1.0]
            if hasattr(cfg.model, "roi_head") and hasattr(cfg.model.roi_head, "bbox_head"):
                bbox_heads = cfg.model.roi_head.bbox_head
                heads = bbox_heads if isinstance(bbox_heads, list) else [bbox_heads]
                for head in heads:
                    head.num_classes = num_classes
                    if hasattr(head, "loss_cls"):
                        head.loss_cls.class_weight = full_class_weights

            target_scale = (config.target_width, config.target_height)
            if hasattr(cfg, "train_pipeline"):
                for step in cfg.train_pipeline:
                    if step.get("type") in ("Resize", "RandomResize"):
                        step["scale"] = target_scale
                        step["keep_ratio"] = True
            if hasattr(cfg, "test_pipeline"):
                for step in cfg.test_pipeline:
                    if step.get("type") == "Resize":
                        step["scale"] = target_scale
                        step["keep_ratio"] = True

            persistent = config.num_workers > 0
            cfg.train_dataloader.dataset.type = "CocoDataset"
            cfg.train_dataloader.dataset.metainfo = {"classes": tuple(CLASS_NAMES)}
            cfg.train_dataloader.dataset.data_root = str(data_dir / "train")
            cfg.train_dataloader.dataset.ann_file = "_annotations.coco.json"
            cfg.train_dataloader.dataset.data_prefix = {"img": ""}
            cfg.train_dataloader.batch_size = config.batch_size
            cfg.train_dataloader.num_workers = config.num_workers
            cfg.train_dataloader.persistent_workers = persistent

            cfg.val_dataloader.dataset.type = "CocoDataset"
            cfg.val_dataloader.dataset.metainfo = {"classes": tuple(CLASS_NAMES)}
            cfg.val_dataloader.dataset.data_root = str(data_dir / "valid")
            cfg.val_dataloader.dataset.ann_file = "_annotations.coco.json"
            cfg.val_dataloader.dataset.data_prefix = {"img": ""}
            cfg.val_dataloader.batch_size = config.batch_size
            cfg.val_dataloader.num_workers = config.num_workers
            cfg.val_dataloader.persistent_workers = persistent

            cfg.val_evaluator = {
                "type": "CocoMetric",
                "ann_file": str(val_coco),
                "metric": "bbox",
                "classwise": True,
            }

            cfg.train_cfg = {"type": "EpochBasedTrainLoop", "max_epochs": config.epochs, "val_interval": 1}
            cfg.val_cfg = {"type": "ValLoop"}

            milestones = _compute_multistep_milestones(config.epochs)
            cfg.param_scheduler = [
                {"type": "LinearLR", "start_factor": 0.001, "by_epoch": False, "begin": 0, "end": 500},
                {
                    "type": "MultiStepLR",
                    "begin": 0,
                    "end": config.epochs,
                    "by_epoch": True,
                    "milestones": milestones,
                    "gamma": 0.1,
                },
            ]

            cfg.work_dir = str(out_dir)

            import torch

            use_amp = config.device != "cpu" and torch.cuda.is_available()
            if use_amp:
                cfg.optim_wrapper = {
                    "type": "AmpOptimWrapper",
                    "optimizer": {"type": "AdamW", "lr": config.lr, "weight_decay": 0.0001},
                    "loss_scale": "dynamic",
                }
            else:
                cfg.optim_wrapper = {
                    "type": "OptimWrapper",
                    "optimizer": {"type": "AdamW", "lr": config.lr, "weight_decay": 0.0001},
                }

            cfg.custom_hooks = [
                {
                    "type": "EarlyStoppingHook",
                    "monitor": "coco/bbox_mAP",
                    "patience": config.patience,
                    "min_delta": DEFAULT_EARLY_STOP_MIN_DELTA,
                },
            ]

            cfg.default_hooks.checkpoint = {
                "type": "CheckpointHook",
                "interval": max(config.epochs, 1),
                "max_keep_ckpts": 1,
                "save_best": "coco/bbox_mAP",
                "rule": "greater",
            }
            cfg.default_hooks.logger = {"type": "LoggerHook", "interval": 20}

            runner = Runner.from_cfg(cfg)

            metrics_hook = EpochMetricsHook(
                out_dir=out_dir,
                history=history,
                shared_state=shared_state,
                pbar=pbar,
            )
            runner.register_hook(metrics_hook, priority="LOW")

            try:
                runner.train()
            finally:
                pbar.close()

            total_time = time.time() - start_time

            best_coco = sorted(out_dir.glob("best_coco_bbox_mAP_*.pth"), key=lambda p: p.name)
            if len(best_coco) > 1:
                raise FileNotFoundError(f"Ambiguous best checkpoints in {out_dir}: {[p.name for p in best_coco]}")
            if not best_coco:
                present = sorted(p.name for p in out_dir.glob("*.pth"))
                raise FileNotFoundError(
                    f"Cascade R-CNN training completed, but no mAP-tracked checkpoint (best_coco_bbox_mAP_*.pth) "
                    f"was found in {out_dir} (present: {present})"
                )
            best = best_coco[0]

            save_summary_reports(
                output_dir=out_dir,
                pipeline_name="Cascade R-CNN Detection Pipeline",
                total_time_sec=total_time,
                target_epochs=config.epochs,
                history=history,
                best_checkpoint=best,
                seed=config.seed,
                train_image_count=train_image_count,
                batch_size=config.batch_size,
                checkpoint_selection_rule="validation coco/bbox_mAP (COCO AP@0.5:0.95)",
                framework_online_augmentations=CASCADE_FRAMEWORK_ONLINE_AUGMENTS,
                extra_metadata={"lr_milestones": milestones, "class_weights": class_weights},
            )

            # Prune non-best periodic epoch checkpoints (keep only best_coco_bbox_mAP_*.pth)
            best_resolved = best.resolve()
            pruned_files = 0
            freed_bytes = 0
            for epoch_ckpt in sorted(out_dir.glob("epoch_*.pth")):
                if epoch_ckpt.resolve() != best_resolved:
                    freed_bytes += epoch_ckpt.stat().st_size
                    epoch_ckpt.unlink()
                    pruned_files += 1
            last_ckpt_marker = out_dir / "last_checkpoint"
            if last_ckpt_marker.exists():
                last_ckpt_marker.unlink()
            if pruned_files:
                logger.info("cascade_rcnn_epoch_checkpoints_pruned", pruned_files=pruned_files, freed_bytes=freed_bytes)

            logger.info("cascade_rcnn_train_complete", checkpoint=str(out_dir / "best.pt"))
            return out_dir / "best.pt"

        return run_cached_step(
            step_name="train_cascade_rcnn",
            target_path=output_dir / "summary_report.json",
            fn=_do_train,
            force=force,
            loader=lambda p: p.parent / "best.pt",
            fingerprint=config_fingerprint(config),
        )

    def export(self, checkpoint: Path, output_dir: Path, format: str = "onnx") -> Path:
        """Export Cascade R-CNN model."""
        output_dir.mkdir(parents=True, exist_ok=True)
        logger.info("cascade_rcnn_export_stub", checkpoint=str(checkpoint), format=format)
        return output_dir / f"model.{format}"


register_trainer("cascade_rcnn", CascadeRCNNTrainer)


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=CascadeRCNNConfig,
        run_fn=lambda cfg: CascadeRCNNTrainer(cfg).train(cfg),
        description="Train Cascade R-CNN",
        required_fields=["data_dir"],
    )
