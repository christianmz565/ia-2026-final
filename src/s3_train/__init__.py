"""s3_train — Model training wrappers for each detection paradigm."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.s3_train.cascade_rcnn import CascadeRCNNTrainer
    from src.s3_train.rf_detr import RFDETRTrainer
    from src.s3_train.yolo26 import YOLO26Trainer

_EXPORTS: dict[str, tuple[str, str]] = {
    "CascadeRCNNTrainer": ("src.s3_train.cascade_rcnn", "CascadeRCNNTrainer"),
    "RFDETRTrainer": ("src.s3_train.rf_detr", "RFDETRTrainer"),
    "YOLO26Trainer": ("src.s3_train.yolo26", "YOLO26Trainer"),
}

__all__ = [
    "CascadeRCNNTrainer",
    "RFDETRTrainer",
    "YOLO26Trainer",
]


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        module_name, attr_name = _EXPORTS[name]
        return getattr(import_module(module_name), attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
