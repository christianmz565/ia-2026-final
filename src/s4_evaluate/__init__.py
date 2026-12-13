"""s4_evaluate — Permissive-floor COCO evaluation, validation calibration, latency, and complexity."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.s4_evaluate.calibrate import calibrate_threshold
    from src.s4_evaluate.complexity import profile_all_models, profile_model_complexity
    from src.s4_evaluate.export import export_results
    from src.s4_evaluate.inference import run_inference
    from src.s4_evaluate.latency import benchmark_all_models, benchmark_model_latency
    from src.s4_evaluate.metrics import compute_metrics

_EXPORTS: dict[str, tuple[str, str]] = {
    "benchmark_all_models": ("src.s4_evaluate.latency", "benchmark_all_models"),
    "benchmark_model_latency": ("src.s4_evaluate.latency", "benchmark_model_latency"),
    "calibrate_threshold": ("src.s4_evaluate.calibrate", "calibrate_threshold"),
    "compute_metrics": ("src.s4_evaluate.metrics", "compute_metrics"),
    "export_results": ("src.s4_evaluate.export", "export_results"),
    "profile_all_models": ("src.s4_evaluate.complexity", "profile_all_models"),
    "profile_model_complexity": ("src.s4_evaluate.complexity", "profile_model_complexity"),
    "run_inference": ("src.s4_evaluate.inference", "run_inference"),
}

__all__ = [
    "benchmark_all_models",
    "benchmark_model_latency",
    "calibrate_threshold",
    "compute_metrics",
    "export_results",
    "profile_all_models",
    "profile_model_complexity",
    "run_inference",
]


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        module_name, attr_name = _EXPORTS[name]
        return getattr(import_module(module_name), attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
