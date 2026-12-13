"""Common utilities and protocols for s3_train model trainers.

Enforces unified standards across all detection models:
- Structured output directory format (history.json, summary_report.json, summary_report.md).
- Progress bar logging (tqdm).
- Standardized periodic metrics and training-provenance reporting (seed, realized steps, selection rule).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import structlog
from tqdm import tqdm

from src.coco_utils import SUPPORTED_IMAGE_SUFFIXES
from src.constants import CLASS_NAMES, TRAIN_SPLIT

logger = structlog.get_logger(__name__)


def setup_training_output_dir(output_dir: Path | str) -> tuple[Path, Path]:
    """Create and return standardized output and checkpoints directories."""
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    checkpoints_dir = out_path / "checkpoints"
    checkpoints_dir.mkdir(parents=True, exist_ok=True)
    return out_path, checkpoints_dir


def count_train_images(data_dir: Path | str) -> int:
    """Count images in ``data_dir/train`` from COCO JSON or images directory."""
    root = Path(data_dir)
    coco_path = root / TRAIN_SPLIT / "_annotations.coco.json"
    if coco_path.exists():
        payload = json.loads(coco_path.read_text(encoding="utf-8"))
        count = len(payload.get("images", []))
        if count <= 0:
            raise ValueError(f"COCO file has zero training images: {coco_path}")
        return count
    images_dir = root / TRAIN_SPLIT / "images"
    if not images_dir.exists():
        raise FileNotFoundError(f"Training images directory not found: {images_dir}")
    count = sum(1 for p in images_dir.iterdir() if p.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES)
    if count <= 0:
        raise ValueError(f"No training images found in {images_dir}")
    return count


def compute_step_matched_epochs(base_epochs: int, base_train_images: int, arm_train_images: int) -> int:
    """Scale epoch budget when an arm expands training image count to match realized optimizer steps."""
    if base_epochs <= 0:
        raise ValueError(f"base_epochs must be positive, got {base_epochs}")
    if base_train_images <= 0 or arm_train_images <= 0:
        raise ValueError(f"Image counts must be positive: base={base_train_images}, arm={arm_train_images}")
    if arm_train_images <= base_train_images:
        return base_epochs
    return max(1, int(round(base_epochs * (base_train_images / arm_train_images))))


def create_epoch_pbar(epochs: int, model_name: str) -> tqdm:
    """Create a standardized tqdm progress bar for epoch iterations."""
    return tqdm(
        range(1, epochs + 1),
        desc=f"Training [{model_name}]",
        unit="epoch",
        dynamic_ncols=True,
    )


def format_per_class_map(raw_per_class: dict[str, float] | None = None) -> dict[str, float]:
    """Format per-class mAP entries for all standard dataset classes."""
    if raw_per_class is None:
        raise ValueError("Per-class mAP map is missing; refusing to fabricate zero scores")
    missing = [name for name in CLASS_NAMES if name not in raw_per_class]
    if missing:
        raise ValueError(f"Per-class mAP is missing classes (refusing zero-fill): {missing}")
    return {name: round(float(raw_per_class[name]), 4) for name in CLASS_NAMES}


def save_epoch_history(output_dir: Path, history: list[dict[str, Any]]) -> Path:
    """Save training metric history incrementally to history.json."""
    history_file = output_dir / "history.json"
    with open(history_file, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)
    return history_file


def save_summary_reports(
    output_dir: Path,
    pipeline_name: str,
    total_time_sec: float,
    target_epochs: int,
    history: list[dict[str, Any]],
    best_checkpoint: Path,
    *,
    seed: int,
    train_image_count: int,
    batch_size: int,
    checkpoint_selection_rule: str,
    framework_online_augmentations: list[str],
    extra_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate standardized summary_report.json, summary_report.md, and ensure best.pt exists."""
    if not history:
        raise ValueError("Cannot write a training summary with an empty epoch history")
    if batch_size <= 0 or train_image_count <= 0:
        raise ValueError(f"Invalid batch_size ({batch_size}) or train_image_count ({train_image_count})")

    best_mAP_50_95 = max(h["val_mAP_50_95"] for h in history)
    best_epoch_record = next(h for h in history if h["val_mAP_50_95"] == best_mAP_50_95)
    best_epoch = int(best_epoch_record["epoch"])

    final_mAP_50 = float(history[-1]["val_mAP_50"])
    final_mAP_50_95 = float(history[-1]["val_mAP_50_95"])
    best_per_class_mAP = best_epoch_record["val_per_class_mAP"]

    epochs_completed = len(history)
    steps_per_epoch = math.ceil(train_image_count / batch_size)
    realized_optimizer_steps = steps_per_epoch * epochs_completed

    summary: dict[str, Any] = {
        "pipeline_name": pipeline_name,
        "seed": int(seed),
        "mixed_precision": True,
        "train_image_count": int(train_image_count),
        "batch_size": int(batch_size),
        "steps_per_epoch": int(steps_per_epoch),
        "realized_optimizer_steps": int(realized_optimizer_steps),
        "checkpoint_selection_rule": checkpoint_selection_rule,
        "framework_online_augmentations": framework_online_augmentations,
        "total_elapsed_seconds": total_time_sec,
        "total_elapsed_hours": total_time_sec / 3600.0,
        "epochs_completed": epochs_completed,
        "target_epochs": target_epochs,
        "average_epoch_time_seconds": total_time_sec / max(1, epochs_completed),
        "best_epoch": best_epoch,
        "final_val_mAP_50": final_mAP_50,
        "final_val_mAP_50_95": final_mAP_50_95,
        "best_val_mAP_50_95": best_mAP_50_95,
        "best_val_per_class_mAP": best_per_class_mAP,
        "best_checkpoint_path": str(best_checkpoint),
        "training_history": history,
    }
    if extra_metadata:
        summary.update(extra_metadata)

    report_json = output_dir / "summary_report.json"
    with open(report_json, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    per_class_rows = "\n".join(f"- **{cls}**: {score:.4f}" for cls, score in best_per_class_mAP.items())

    report_md = f"""# {pipeline_name} Training Summary Report

## 1. Overview
- **Pipeline:** {pipeline_name}
- **Seed:** {seed}
- **Mixed Precision (AMP):** Enabled
- **Train Images / Batch Size:** {train_image_count} / {batch_size} ({steps_per_epoch} steps/epoch)
- **Realized Optimizer Steps:** {realized_optimizer_steps}
- **Checkpoint Selection Rule:** {checkpoint_selection_rule}
- **Total Elapsed Time:** {total_time_sec / 60.0:.2f} minutes ({total_time_sec / 3600.0:.2f} hours)
- **Epochs Completed:** {epochs_completed} / {target_epochs}

## 2. Performance Metrics
- **Best Epoch:** {best_epoch}
- **Best Validation $mAP_{{50:95}}$:** {best_mAP_50_95:.4f}
- **Final Validation $mAP_{{50}}$:** {final_mAP_50:.4f}
- **Final Validation $mAP_{{50:95}}$:** {final_mAP_50_95:.4f}

### Per-Class Validation mAP (Best Epoch {best_epoch})
{per_class_rows}

## 3. Artifacts
- **Output Directory:** `{output_dir}`
- **Best Checkpoint:** `{best_checkpoint}`
- **Metrics History:** `{output_dir / "history.json"}`
"""
    with open(output_dir / "summary_report.md", "w", encoding="utf-8") as f:
        f.write(report_md)

    best_pt = output_dir / "best.pt"
    if best_checkpoint.exists() and best_checkpoint.resolve() != best_pt.resolve():
        if best_pt.exists() or best_pt.is_symlink():
            best_pt.unlink()
        try:
            rel_target = best_checkpoint.relative_to(output_dir)
        except ValueError:
            raise ValueError(f"Best checkpoint is outside the output dir: {best_checkpoint}") from None
        best_pt.symlink_to(best_checkpoint.name if best_checkpoint.parent == output_dir else rel_target)
        logger.info("standardized_best_pt_created", source=str(rel_target), target=str(best_pt))

    return summary
