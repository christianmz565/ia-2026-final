"""RF-DETR training wrapper.

Supports automatic mixed precision (AMP FP16), rectangular (960x384) training,
multi-seed reproducibility, train-only effective-number class weights, and fast
training without unnecessary activation recomputation or per-epoch 512MB dumps.

Standalone usage:
    uv run python -m src.s3_train.rf_detr [--data-dir PATH] [--epochs 50]
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import structlog
import torch

from src.caching import config_fingerprint, run_cached_step
from src.config import RFDETRConfig
from src.constants import (
    CLASS_NAMES,
    DEFAULT_EARLY_STOP_MIN_DELTA,
    S3_OUTPUT,
    SPLIT_DATASET,
    TARGET_IMG_HEIGHT,
    TARGET_IMG_WIDTH,
)
from src.s1_prepare.class_weights import load_train_class_weights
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

RFDETR_PINNED_VERSION = "1.3.0"
RFDETR_FRAMEWORK_ONLINE_AUGMENTS: list[str] = [
    "RandomHorizontalFlip(prob=0.5)",
]


def patch_rfdetr_class_weights(class_weights: list[float]) -> None:
    """Patch rfdetr.models.lwdetr.SetCriterion.loss_labels to apply train-split class weights."""
    try:
        import rfdetr.models.lwdetr as lwdetr_mod

        orig_loss_labels = getattr(lwdetr_mod.SetCriterion, "__orig_loss_labels__", lwdetr_mod.SetCriterion.loss_labels)
        lwdetr_mod.SetCriterion.__orig_loss_labels__ = orig_loss_labels  # type: ignore[attr-defined]
        weights_snapshot = list(class_weights)

        def weighted_loss_labels(
            self: Any, outputs: Any, targets: Any, indices: Any, num_boxes: Any, log: bool = True
        ) -> Any:
            assert "pred_logits" in outputs
            src_logits = outputs["pred_logits"]
            idx = self._get_src_permutation_idx(indices)
            target_classes_o = torch.cat([t["labels"][J] for t, (_, J) in zip(targets, indices, strict=False)])

            if self.ia_bce_loss:
                alpha = self.focal_alpha
                gamma = 2
                src_boxes = outputs["pred_boxes"][idx]
                target_boxes = torch.cat([t["boxes"][i] for t, (_, i) in zip(targets, indices, strict=False)], dim=0)

                iou_targets = torch.diag(
                    lwdetr_mod.box_ops.box_iou(  # type: ignore[attr-defined]
                        lwdetr_mod.box_ops.box_cxcywh_to_xyxy(src_boxes.detach()),  # type: ignore[attr-defined]
                        lwdetr_mod.box_ops.box_cxcywh_to_xyxy(target_boxes),  # type: ignore[attr-defined]
                    )[0]
                )
                pos_ious = iou_targets.clone().detach()
                prob = src_logits.sigmoid()
                pos_weights = torch.zeros_like(src_logits)
                neg_weights = prob**gamma

                pos_ind = list(idx)
                pos_ind.append(target_classes_o)

                t = prob[pos_ind].pow(alpha) * pos_ious.pow(1 - alpha)
                t = torch.clamp(t, 0.01).detach()

                cw = torch.tensor(weights_snapshot, dtype=t.dtype, device=t.device)
                w = cw[target_classes_o]
                pos_weights[pos_ind] = (t * w).to(pos_weights.dtype)
                neg_weights[pos_ind] = 1 - t.to(neg_weights.dtype)

                loss_ce = neg_weights * src_logits - torch.nn.functional.logsigmoid(src_logits) * (
                    pos_weights + neg_weights
                )
                loss_ce = loss_ce.sum() / num_boxes

                losses = {"loss_ce": loss_ce}
                if log:
                    losses["class_error"] = 100 - lwdetr_mod.accuracy(src_logits[idx], target_classes_o)[0]  # type: ignore[attr-defined]
                return losses

            return orig_loss_labels(self, outputs, targets, indices, num_boxes, log=log)

        lwdetr_mod.SetCriterion.loss_labels = weighted_loss_labels
    except Exception as err:
        raise RuntimeError(f"RF-DETR class-weights patch failed; training without it is forbidden: {err}") from err


def patch_rfdetr_coco_extended_metrics() -> None:
    """Patch rfdetr.engine.coco_extended_metrics to prevent TypeError with 2D array scalar conversions."""
    try:
        import numpy as np
        import rfdetr.engine as rf_engine

        def safe_coco_extended_metrics(coco_eval: Any) -> dict[str, Any]:
            iou_thrs, rec_thrs = coco_eval.params.iouThrs, coco_eval.params.recThrs
            iou50_match = np.argwhere(np.isclose(iou_thrs, 0.50))
            iou50_idx = int(iou50_match[0, 0]) if iou50_match.size > 0 else 0
            area_idx, maxdet_idx = 0, 2

            P = coco_eval.eval["precision"]
            S = coco_eval.eval["scores"]

            prec_raw = P[iou50_idx, :, :, area_idx, maxdet_idx]
            prec = prec_raw.copy().astype(float)
            prec[prec < 0] = np.nan

            f1_cls = 2 * prec * rec_thrs[:, None] / (prec + rec_thrs[:, None])
            f1_macro = np.nanmean(f1_cls, axis=1)
            best_j = int(f1_macro.argmax())

            macro_precision = float(np.nanmean(prec[best_j]))
            macro_recall = float(rec_thrs[best_j])

            score_vec = S[iou50_idx, best_j, :, area_idx, maxdet_idx].astype(float)
            score_vec[prec_raw[best_j] < 0] = np.nan

            map_50_95, map_50 = float(coco_eval.stats[0]), float(coco_eval.stats[1])

            per_class = []
            cat_ids = coco_eval.params.catIds
            cat_id_to_name = {c["id"]: c["name"] for c in coco_eval.cocoGt.loadCats(cat_ids)}
            for k, cid in enumerate(cat_ids):
                p_slice = P[:, :, k, area_idx, maxdet_idx]
                valid = p_slice > -1
                ap_50_95 = float(p_slice[valid].mean()) if valid.any() else float("nan")
                ap_50 = (
                    float(p_slice[iou50_idx][p_slice[iou50_idx] > -1].mean())
                    if (p_slice[iou50_idx] > -1).any()
                    else float("nan")
                )
                pc = float(prec[best_j, k]) if prec_raw[best_j, k] > -1 else float("nan")
                rc = macro_recall
                if np.isnan(ap_50_95) or np.isnan(ap_50) or np.isnan(pc) or np.isnan(rc):
                    continue
                per_class.append(
                    {
                        "class": cat_id_to_name[int(cid)],
                        "map@50:95": ap_50_95,
                        "map@50": ap_50,
                        "precision": pc,
                        "recall": rc,
                    }
                )

            per_class.append(
                {
                    "class": "all",
                    "map@50:95": map_50_95,
                    "map@50": map_50,
                    "precision": macro_precision,
                    "recall": macro_recall,
                }
            )
            return {
                "class_map": per_class,
                "map": map_50,
                "precision": macro_precision,
                "recall": macro_recall,
            }

        rf_engine.coco_extended_metrics = safe_coco_extended_metrics
    except Exception as err:
        raise RuntimeError(f"RF-DETR metrics patch failed; training without it is forbidden: {err}") from err


def patch_rfdetr_rect_transforms(
    target_height: int = TARGET_IMG_HEIGHT,
    target_width: int = TARGET_IMG_WIDTH,
) -> None:
    """Install a static rectangular transform factory for RF-DETR 1.3.0 training."""
    try:
        import rfdetr
        import rfdetr.datasets.coco as coco_mod
        import rfdetr.datasets.transforms as lib_transforms

        try:
            from importlib.metadata import version as _pkg_version

            version = _pkg_version("rfdetr")
        except Exception:
            version = getattr(rfdetr, "__version__", "unknown")
        if version != RFDETR_PINNED_VERSION:
            raise RuntimeError(
                f"RF-DETR rectangular-transforms patch verified against {RFDETR_PINNED_VERSION}, "
                f"found {version}; training without review is forbidden"
            )
        if target_height % 32 != 0 or target_width % 32 != 0:
            raise ValueError(f"Rectangular canvas {(target_height, target_width)} violates the backbone /32 gate")

        installed = getattr(coco_mod.make_coco_transforms, "__rfdetr_rect_hw__", None)
        if installed is not None:
            if installed != (target_height, target_width):
                raise RuntimeError(
                    f"Conflicting rectangular canvas installed {installed}, requested {(target_height, target_width)}"
                )
            return

        class RectangularResize:
            """Stretch to a fixed ``(height, width)`` canvas, mirroring ``SquareResize``."""

            def __init__(self, size: tuple[int, int]) -> None:
                self.size = size

            def __call__(self, img: Any, target: Any = None) -> Any:
                import torchvision.transforms.functional as func

                height, width = self.size
                rescaled_img = func.resize(img, [height, width])
                if target is None:
                    return rescaled_img, None
                rescaled_w, rescaled_h = width, height
                if hasattr(img, "size") and not callable(img.size):
                    orig_w, orig_h = img.size[0], img.size[1]
                else:
                    orig_h, orig_w = img.shape[-2:]
                ratio_width = float(rescaled_w) / float(orig_w)
                ratio_height = float(rescaled_h) / float(orig_h)

                target = target.copy()
                if "boxes" in target:
                    boxes = target["boxes"]
                    target["boxes"] = boxes * torch.as_tensor([ratio_width, ratio_height, ratio_width, ratio_height])
                if "area" in target:
                    target["area"] = target["area"] * (ratio_width * ratio_height)
                target["size"] = torch.tensor([rescaled_h, rescaled_w])
                if "masks" in target:
                    from rfdetr.util.misc import interpolate

                    target["masks"] = (
                        interpolate(target["masks"][:, None].float(), [rescaled_h, rescaled_w], mode="nearest")[:, 0]
                        > 0.5
                    )
                return rescaled_img, target

        normalize = lib_transforms.Compose(
            [
                lib_transforms.ToTensor(),
                lib_transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
            ]
        )

        def make_coco_transforms_rect(
            image_set: str,
            resolution: int,
            multi_scale: bool = False,
            expanded_scales: bool = False,
            **kwargs: Any,
        ) -> Any:
            if multi_scale or expanded_scales:
                raise ValueError("Rectangular factory requires multi_scale=False and expanded_scales=False")
            rect = RectangularResize((target_height, target_width))
            if image_set == "train":
                return lib_transforms.Compose([lib_transforms.RandomHorizontalFlip(), rect, normalize])
            if image_set in ("val", "test", "val_speed"):
                return lib_transforms.Compose([rect, normalize])
            raise ValueError(f"unknown {image_set}")

        make_coco_transforms_rect.__rfdetr_rect_hw__ = (target_height, target_width)  # type: ignore[attr-defined]
        coco_mod.make_coco_transforms = make_coco_transforms_rect
        logger.info(
            "rfdetr_rect_transforms_patched",
            version=version,
            target_height=target_height,
            target_width=target_width,
        )
    except Exception as err:
        raise RuntimeError(
            f"RF-DETR rectangular-transforms patch failed; training without it is forbidden: {err}"
        ) from err


class RFDETRTrainer:
    """Train RF-DETR model with AMP, multi-seed support, and fast checkpoint handling."""

    name = "rf_detr"

    def __init__(self, config: RFDETRConfig | None = None) -> None:
        self.config = config or RFDETRConfig()

    def train(self, config: RFDETRConfig | None = None, force: bool = False) -> Path:
        """Train RF-DETR model and save standardized outputs."""
        config = config or self.config
        if config.square_resize:
            raise ValueError("Rectangular RF-DETR pipeline requires square_resize=False")
        configure_torch_backend()
        seed_all(config.seed)
        data_dir = Path(config.data_dir) if config.data_dir else SPLIT_DATASET
        output_dir = Path(config.output_dir) if config.output_dir else S3_OUTPUT / "rf_detr"

        def _do_train() -> Path:
            class_weights = load_train_class_weights(SPLIT_DATASET)
            patch_rfdetr_coco_extended_metrics()
            patch_rfdetr_class_weights(class_weights)
            patch_rfdetr_rect_transforms()
            from rfdetr.detr import RFDETRMedium

            out_dir, _ = setup_training_output_dir(output_dir)
            train_image_count = count_train_images(data_dir)

            logger.info(
                "rf_detr_train_start",
                data_dir=str(data_dir),
                output_dir=str(out_dir),
                epochs=config.epochs,
                batch=config.batch,
                lr=config.lr0,
                seed=config.seed,
                num_workers=config.num_workers,
                gradient_checkpointing=config.gradient_checkpointing,
                amp=True,
                resolution=config.imgsz,
            )

            start_time = time.time()
            history: list[dict[str, Any]] = []
            pbar = create_epoch_pbar(config.epochs, "RF-DETR")
            epoch_start_time = time.time()

            def on_fit_epoch_end(stats: dict[str, Any] | None = None, **kwargs: Any) -> None:
                nonlocal epoch_start_time
                now = time.time()
                epoch_duration = round(now - epoch_start_time, 2)
                epoch_start_time = now

                if not kwargs and not stats:
                    raise ValueError("RF-DETR epoch callback received an empty payload")
                payload = kwargs if kwargs else (stats or {})
                if "epoch" not in payload:
                    raise ValueError("RF-DETR epoch payload is missing the epoch key")

                epoch = int(payload["epoch"]) + 1
                train_loss = float(payload["train_loss"])
                if "test_loss" in payload:
                    val_loss: float | None = float(payload["test_loss"])
                elif "val_loss" in payload:
                    val_loss = float(payload["val_loss"])
                else:
                    val_loss = None

                if "ema_test_coco_eval_bbox" in payload:
                    coco_bbox = payload["ema_test_coco_eval_bbox"]
                elif "test_coco_eval_bbox" in payload:
                    coco_bbox = payload["test_coco_eval_bbox"]
                else:
                    raise ValueError("RF-DETR epoch payload carries no coco eval bbox")
                mAP_50_95 = float(coco_bbox[0])
                mAP_50 = float(coco_bbox[1])

                raw_per_class: dict[str, float] = {}
                results_json = payload.get("ema_test_results_json", payload.get("test_results_json", {}))
                if isinstance(results_json, dict):
                    for entry in results_json.get("class_map", []):
                        if isinstance(entry, dict):
                            name = entry.get("class", "")
                            if name and name != "all":
                                raw_per_class[name] = float(entry["map@50:95"])

                val_per_class = format_per_class_map(raw_per_class)

                epoch_data = {
                    "epoch": epoch,
                    "epoch_time_sec": epoch_duration,
                    "train_loss": round(train_loss, 4),
                    "val_loss": round(val_loss, 4) if val_loss is not None else None,
                    "val_mAP_50": round(mAP_50, 4),
                    "val_mAP_50_95": round(mAP_50_95, 4),
                    "val_per_class_mAP": val_per_class,
                }
                history.append(epoch_data)
                save_epoch_history(out_dir, history)

                pbar.set_postfix(
                    {"mAP50": f"{mAP_50:.3f}", "mAP50-95": f"{mAP_50_95:.3f}", "time_s": f"{epoch_duration:.1f}"}
                )
                pbar.update(1)

            model = RFDETRMedium(
                resolution=config.imgsz,
                gradient_checkpointing=config.gradient_checkpointing,
            )
            if hasattr(model, "callbacks") and isinstance(model.callbacks, dict):
                model.callbacks.setdefault("on_fit_epoch_end", []).append(on_fit_epoch_end)

            warmup_epochs = min(5, max(0, config.epochs - 1))
            try:
                model.train(
                    dataset_dir=str(data_dir),
                    output_dir=str(out_dir),
                    epochs=config.epochs,
                    batch_size=config.batch,
                    lr=config.lr0,
                    seed=int(config.seed),
                    amp=config.device != "cpu" and torch.cuda.is_available(),
                    weight_decay=1e-4,
                    warmup_epochs=warmup_epochs,
                    early_stopping=True,
                    early_stopping_patience=config.patience,
                    early_stopping_min_delta=DEFAULT_EARLY_STOP_MIN_DELTA,
                    class_names=CLASS_NAMES,
                    square_resize_div_64=config.square_resize,
                    multi_scale=False,
                    expanded_scales=False,
                    checkpoint_interval=max(config.epochs, 1),
                    num_workers=config.num_workers,
                )
            finally:
                pbar.close()

            total_time = time.time() - start_time

            best_candidates = [
                out_dir / "checkpoint_best_total.pth",
                out_dir / "checkpoint_best_regular.pth",
                out_dir / "checkpoint_best_ema.pth",
            ]
            best: Path | None = None
            for cand in best_candidates:
                if cand.exists() and cand.stat().st_size > 0:
                    best = cand
                    break

            if best is None:
                present = sorted(p.name for p in out_dir.glob("*.pth"))
                raise FileNotFoundError(
                    f"RF-DETR training completed, but no best-track checkpoint (checkpoint_best_*.pth) "
                    f"was found in {out_dir} (present: {present})"
                )

            save_summary_reports(
                output_dir=out_dir,
                pipeline_name="RF-DETR Detection Pipeline",
                total_time_sec=total_time,
                target_epochs=config.epochs,
                history=history,
                best_checkpoint=best,
                seed=config.seed,
                train_image_count=train_image_count,
                batch_size=config.batch,
                checkpoint_selection_rule="validation COCO AP@0.5:0.95 (best of EMA and regular weights)",
                framework_online_augmentations=RFDETR_FRAMEWORK_ONLINE_AUGMENTS,
                extra_metadata={
                    "warmup_epochs": warmup_epochs,
                    "gradient_checkpointing": config.gradient_checkpointing,
                    "class_weights": class_weights,
                },
            )

            # Prune non-selected checkpoints (full optimizer/EMA states are ~511 MiB each)
            best_resolved = best.resolve()
            prune_candidates = (
                list(out_dir.glob("checkpoint[0-9]*.pth"))
                + list(out_dir.glob("checkpoint_best_*.pth"))
                + [out_dir / "checkpoint.pth"]
            )
            pruned_files = 0
            freed_bytes = 0
            for ckpt_path in sorted(set(prune_candidates)):
                if ckpt_path.exists() and ckpt_path.resolve() != best_resolved:
                    freed_bytes += ckpt_path.stat().st_size
                    ckpt_path.unlink()
                    pruned_files += 1
            if pruned_files:
                logger.info("rf_detr_non_best_checkpoints_pruned", pruned_files=pruned_files, freed_bytes=freed_bytes)

            logger.info("rf_detr_train_complete", checkpoint=str(out_dir / "best.pt"))
            return out_dir / "best.pt"

        return run_cached_step(
            step_name="train_rf_detr",
            target_path=output_dir / "summary_report.json",
            fn=_do_train,
            force=force,
            loader=lambda p: p.parent / "best.pt",
            fingerprint=config_fingerprint(config),
        )

    def export(self, checkpoint: Path, output_dir: Path, format: str = "onnx") -> Path:
        """Export RF-DETR model."""
        output_dir.mkdir(parents=True, exist_ok=True)
        logger.info("rf_detr_export_stub", checkpoint=str(checkpoint), format=format)
        return output_dir / f"model.{format}"


register_trainer("rf_detr", RFDETRTrainer)


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=RFDETRConfig,
        run_fn=lambda cfg: RFDETRTrainer(cfg).train(cfg),
        description="Train RF-DETR",
        required_fields=["data_dir"],
    )
