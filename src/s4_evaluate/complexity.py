"""Model complexity profiling: parameter counts (M), checkpoint size (MB), and GFLOPs at 960x384.

Uses PyTorch's native ``torch.utils.flop_counter.FlopCounterMode`` for consistent FLOP
accounting across Cascade R-CNN (ResNet-50 + FPN), YOLO26m, and RF-DETR-m.

Standalone usage:
    uv run python -m src.s4_evaluate.complexity
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import structlog
import torch
from torch.utils.flop_counter import FlopCounterMode

from src.constants import (
    COMPLEXITY_FILENAME,
    EVAL_SCORE_FLOOR,
    S4_OUTPUT,
    TARGET_IMG_HEIGHT,
    TARGET_IMG_WIDTH,
)
from src.s4_evaluate.inference import MAX_DETS_PER_IMAGE, _detect_model_type, _find_checkpoint, _load_detector

logger = structlog.get_logger(__name__)


def _count_params(module: torch.nn.Module) -> tuple[int, int]:
    """Return ``(total_params, trainable_params)`` for a PyTorch module."""
    total = sum(p.numel() for p in module.parameters())
    trainable = sum(p.numel() for p in module.parameters() if p.requires_grad)
    return total, trainable


def profile_model_complexity(
    model_path: Path | str,
    device: str | None = None,
    resolution: int = 512,
) -> dict[str, Any]:
    """Measure exact parameters (M), checkpoint size (MB), and GFLOPs at ``(1, 3, 384, 960)``."""
    resolved_device = device or ("cuda:0" if torch.cuda.is_available() else "cpu")
    model_dir = Path(model_path)
    resolved_ckpt = _find_checkpoint(model_dir)
    model_type = _detect_model_type(model_dir)

    detector, _ = _load_detector(
        model_type=model_type,
        resolved_checkpoint=resolved_ckpt,
        resolved_device=resolved_device,
        score_floor=EVAL_SCORE_FLOOR,
        max_det=MAX_DETS_PER_IMAGE,
        resolution=resolution,
    )

    dummy = torch.randn(1, 3, TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH, device=resolved_device)

    if model_type == "yolo26":
        nn_module: torch.nn.Module = detector.model.to(resolved_device).eval()

        def _forward() -> None:
            nn_module(dummy)

    elif model_type == "cascade_rcnn":
        from mmdet.structures import DetDataSample

        nn_module = detector.eval()
        data_sample = DetDataSample(
            metainfo={
                "img_shape": (TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH),
                "ori_shape": (TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH),
                "pad_shape": (TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH),
                "scale_factor": (1.0, 1.0),
                "batch_input_shape": (TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH),
            }
        )

        def _forward() -> None:
            nn_module.predict(dummy, [data_sample])

    elif model_type == "rf_detr":
        nn_module = detector.model.model.to(resolved_device).eval()

        def _forward() -> None:
            nn_module(dummy)

    else:
        raise ValueError(f"Unsupported model_type: {model_type!r}")

    total_params, trainable_params = _count_params(nn_module)
    with torch.inference_mode(), FlopCounterMode(display=False) as flop_counter:
        _forward()
    total_flops = int(flop_counter.get_total_flops())

    ckpt_mb = round(resolved_ckpt.stat().st_size / (1024 * 1024), 2)
    result: dict[str, Any] = {
        "model": model_type,
        "checkpoint": str(resolved_ckpt),
        "input_shape_nchw": [1, 3, TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH],
        "total_params": total_params,
        "params_m": round(total_params / 1e6, 2),
        "trainable_params": trainable_params,
        "gflops": round(total_flops / 1e9, 2),
        "checkpoint_size_mb": ckpt_mb,
    }
    logger.info("model_complexity_profiled", **result)
    return result


def profile_all_models(
    model_dirs: dict[str, Path],
    output_path: Path | str | None = None,
    device: str | None = None,
) -> dict[str, Any]:
    """Profile parameter count and GFLOPs for all detector paradigms and write JSON."""
    results: dict[str, Any] = {}
    for model_name, model_dir in model_dirs.items():
        results[model_name] = profile_model_complexity(model_path=model_dir, device=device)
    resolved_out = Path(output_path or (S4_OUTPUT / COMPLEXITY_FILENAME))
    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    logger.info("model_complexity_all_saved", output=str(resolved_out), models=list(results.keys()))
    return results
