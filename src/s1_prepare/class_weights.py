"""Effective-number class weights (Cui et al., 2019) computed strictly from the train split.

Standalone usage:
    uv run python -m src.s1_prepare.class_weights [--data-dir PATH] [--split train]
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, Field

from src.constants import (
    CLASS_NAMES,
    CLASS_WEIGHTS_FILENAME,
    EFFECTIVE_NUMBER_BETA,
    NUM_CLASSES,
    SPLIT_DATASET,
    TRAIN_SPLIT,
)
from src.utils import read_yolo_labels

logger = structlog.get_logger(__name__)


def compute_class_weights(
    data_dir: Path | str,
    split: str = TRAIN_SPLIT,
    beta: float = EFFECTIVE_NUMBER_BETA,
    output_path: Path | str | None = None,
) -> list[float]:
    """Compute normalized effective-number weights strictly from one split's labels.

    Weight per class is ``(1 - beta) / (1 - beta**n)`` normalized to mean 1.0.
    Classes with zero samples raise instead of receiving a fabricated weight.
    Persists ``class_weights.json`` alongside the split when ``output_path`` is set
    or defaults to ``Path(data_dir) / CLASS_WEIGHTS_FILENAME``.
    """
    split_root = Path(data_dir)
    labels_dir = split_root / split / "labels"
    if not labels_dir.exists():
        raise FileNotFoundError(f"Labels directory not found: {labels_dir}")
    counts = [0] * NUM_CLASSES
    files = sorted(labels_dir.glob("*.txt"))
    if not files:
        raise FileNotFoundError(f"No label files found in {labels_dir}")
    for label_path in files:
        for box in read_yolo_labels(label_path):
            if not 0 <= box.class_id < NUM_CLASSES:
                raise ValueError(f"class_id {box.class_id} out of range in {label_path}")
            counts[box.class_id] += 1
    empty = [CLASS_NAMES[i] for i, n in enumerate(counts) if n == 0]
    if empty:
        raise ValueError(f"Cannot weight classes with zero samples in split {split!r}: {empty}")

    raw = [(1.0 - beta) / (1.0 - beta**n) for n in counts]
    mean = sum(raw) / len(raw)
    weights = [round(w / mean, 4) for w in raw]

    payload: dict[str, Any] = {
        "split": split,
        "beta": beta,
        "counts": dict(zip(CLASS_NAMES, counts, strict=True)),
        "weights_by_class": dict(zip(CLASS_NAMES, weights, strict=True)),
        "weights_list": weights,
    }
    resolved_out = Path(output_path) if output_path is not None else split_root / CLASS_WEIGHTS_FILENAME
    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    resolved_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    logger.info(
        "class_weights_computed",
        split=split,
        counts=payload["counts"],
        weights=weights,
        output=str(resolved_out),
    )
    return weights


def load_train_class_weights(split_root: Path | str | None = None) -> list[float]:
    """Load effective-number class weights produced from the active train split.

    Fails fast if ``class_weights.json`` is missing or malformed; never falls back
    to stale hardcoded constants.
    """
    root = Path(split_root) if split_root is not None else SPLIT_DATASET
    weights_path = root / CLASS_WEIGHTS_FILENAME
    if not weights_path.exists():
        raise FileNotFoundError(f"Train-split class weights file not found: {weights_path}. Run s1_prepare first.")
    payload = json.loads(weights_path.read_text(encoding="utf-8"))
    weights = payload.get("weights_list")
    if not isinstance(weights, list) or len(weights) != NUM_CLASSES:
        raise ValueError(f"Malformed weights_list in {weights_path}: expected {NUM_CLASSES} floats, got {weights!r}")
    return [float(w) for w in weights]


class ClassWeightsConfig(BaseModel):
    """Configuration for class-weight recomputation."""

    data_dir: str = Field(default="", description="Split root (defaults to SPLIT_DATASET)")
    split: str = Field(default=TRAIN_SPLIT, description="Split to count")


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    def _run(cfg: ClassWeightsConfig) -> None:
        weights = compute_class_weights(cfg.data_dir or SPLIT_DATASET, split=cfg.split)
        print(json.dumps({"weights_list": weights}, indent=2))

    standalone_main(
        config_model=ClassWeightsConfig,
        run_fn=_run,
        description="Recompute effective-number class weights strictly from the train split",
    )
