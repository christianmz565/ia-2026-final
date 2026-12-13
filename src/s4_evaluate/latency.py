"""Dedicated GPU latency benchmark with model preloading, warmup, and CUDA event sync.

Separates pure model forward + postprocessing latency (images pre-decoded in RAM) from
end-to-end disk-read + preprocess + inference latency so timings are reproducible and
invariant across augmentation arms of the same architecture.

Standalone usage:
    uv run python -m src.s4_evaluate.latency
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import structlog
import torch

from src.coco_utils import SUPPORTED_IMAGE_SUFFIXES
from src.constants import (
    EVAL_SCORE_FLOOR,
    LATENCY_FILENAME,
    LATENCY_WARMUP_ITERS,
    S4_OUTPUT,
    TARGET_IMG_HEIGHT,
    TARGET_IMG_WIDTH,
)
from src.s4_evaluate.inference import (
    MAX_DETS_PER_IMAGE,
    _detect_model_type,
    _find_checkpoint,
    _load_detector,
    _rfdetr_predict_rect,
)
from src.utils import configure_torch_backend

logger = structlog.get_logger(__name__)


def _summarize_timings(ms_list: list[float]) -> dict[str, float]:
    """Compute mean, std, median (p50), p95 ms/image, and throughput FPS."""
    if not ms_list:
        raise ValueError("Cannot summarize empty latency timing list")
    arr = np.asarray(ms_list, dtype=float)
    mean_ms = float(np.mean(arr))
    return {
        "mean_ms": round(mean_ms, 3),
        "std_ms": round(float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0, 3),
        "p50_ms": round(float(np.percentile(arr, 50)), 3),
        "p95_ms": round(float(np.percentile(arr, 95)), 3),
        "fps": round(1000.0 / mean_ms, 2) if mean_ms > 0 else 0.0,
    }


def benchmark_model_latency(
    model_path: Path | str,
    data_dir: Path | str,
    device: str | None = None,
    warmup_iters: int = LATENCY_WARMUP_ITERS,
    resolution: int = 512,
    score_floor: float = EVAL_SCORE_FLOOR,
) -> dict[str, Any]:
    """Benchmark batch=1 forward+postprocess and end-to-end latency for one trained model."""
    configure_torch_backend()
    resolved_device = device or ("cuda:0" if torch.cuda.is_available() else "cpu")
    use_cuda = resolved_device.startswith("cuda") and torch.cuda.is_available()

    model_dir = Path(model_path)
    resolved_ckpt = _find_checkpoint(model_dir)
    model_type = _detect_model_type(model_dir)

    images_dir = Path(data_dir) / "images"
    if not images_dir.exists():
        raise FileNotFoundError(f"Benchmark images directory not found: {images_dir}")
    img_paths = sorted(p for p in images_dir.iterdir() if p.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES)
    if not img_paths:
        raise FileNotFoundError(f"No benchmark images found in {images_dir}")

    # Pre-decode images into RAM for pure forward+postprocess timing
    decoded_bgr: list[np.ndarray] = []
    for p in img_paths:
        im = cv2.imread(str(p))
        if im is None:
            raise FileNotFoundError(f"Failed to decode benchmark image: {p}")
        decoded_bgr.append(im)

    detector, _ = _load_detector(
        model_type=model_type,
        resolved_checkpoint=resolved_ckpt,
        resolved_device=resolved_device,
        score_floor=score_floor,
        max_det=MAX_DETS_PER_IMAGE,
        resolution=resolution,
    )

    def _run_one_array(img_bgr: np.ndarray) -> None:
        if model_type == "yolo26":
            detector.predict(
                img_bgr,
                conf=score_floor,
                max_det=MAX_DETS_PER_IMAGE,
                device=resolved_device,
                imgsz=[TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH],
                verbose=False,
            )
        elif model_type == "cascade_rcnn":
            from mmdet.apis import inference_detector

            inference_detector(detector, img_bgr)
        elif model_type == "rf_detr":
            img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
            _rfdetr_predict_rect(
                detector,
                img_rgb,
                score_floor,
                TARGET_IMG_HEIGHT,
                TARGET_IMG_WIDTH,
                max_det=MAX_DETS_PER_IMAGE,
            )
        else:
            raise ValueError(f"Unsupported model_type: {model_type!r}")

    # Warmup passes (untimed)
    for i in range(warmup_iters):
        _run_one_array(decoded_bgr[i % len(decoded_bgr)])
    if use_cuda:
        torch.cuda.synchronize()

    # Pure model forward + postprocess timing (from pre-decoded RAM arrays)
    forward_ms: list[float] = []
    for img_bgr in decoded_bgr:
        if use_cuda:
            start_evt = torch.cuda.Event(enable_timing=True)
            end_evt = torch.cuda.Event(enable_timing=True)
            start_evt.record()
            _run_one_array(img_bgr)
            end_evt.record()
            torch.cuda.synchronize()
            forward_ms.append(float(start_evt.elapsed_time(end_evt)))
        else:
            t0 = time.perf_counter()
            _run_one_array(img_bgr)
            forward_ms.append((time.perf_counter() - t0) * 1000.0)

    # End-to-end timing (includes disk JPEG decode + forward + postprocess)
    e2e_ms: list[float] = []
    for img_p in img_paths:
        if use_cuda:
            torch.cuda.synchronize()
        t0 = time.perf_counter()
        im = cv2.imread(str(img_p))
        if im is None:
            raise FileNotFoundError(f"Failed to decode image during e2e timing: {img_p}")
        _run_one_array(im)
        if use_cuda:
            torch.cuda.synchronize()
        e2e_ms.append((time.perf_counter() - t0) * 1000.0)

    gpu_name = torch.cuda.get_device_name(0) if use_cuda else "cpu"
    result: dict[str, Any] = {
        "model": model_type,
        "checkpoint": str(resolved_ckpt),
        "device": resolved_device,
        "hardware": gpu_name,
        "batch_size": 1,
        "input_resolution_hw": [TARGET_IMG_HEIGHT, TARGET_IMG_WIDTH],
        "warmup_iters": warmup_iters,
        "num_timed_images": len(img_paths),
        "forward_postprocess": _summarize_timings(forward_ms),
        "end_to_end_with_disk_io": _summarize_timings(e2e_ms),
    }
    logger.info(
        "latency_benchmark_complete",
        model=model_type,
        forward_mean_ms=result["forward_postprocess"]["mean_ms"],
        e2e_mean_ms=result["end_to_end_with_disk_io"]["mean_ms"],
        hardware=gpu_name,
    )
    return result


def benchmark_all_models(
    model_dirs: dict[str, Path],
    data_dir: Path | str,
    output_path: Path | str | None = None,
    device: str | None = None,
    warmup_iters: int = LATENCY_WARMUP_ITERS,
) -> dict[str, Any]:
    """Run dedicated latency benchmark across all detector paradigms and persist JSON."""
    results: dict[str, Any] = {}
    for model_name, model_dir in model_dirs.items():
        results[model_name] = benchmark_model_latency(
            model_path=model_dir,
            data_dir=data_dir,
            device=device,
            warmup_iters=warmup_iters,
        )
    resolved_out = Path(output_path or (S4_OUTPUT / LATENCY_FILENAME))
    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    logger.info("latency_benchmark_all_saved", output=str(resolved_out), models=list(results.keys()))
    return results
