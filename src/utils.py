"""Shared utilities: bounding-box helpers, board ID parsing, image I/O, and seeding."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from src.constants import BOARD_SEQ_DIGITS, DEFAULT_SEED


@dataclass
class BBox:
    """Normalized bounding box in YOLO format (center_x, center_y, w, h).

    All coordinates are relative to image dimensions (0.0 - 1.0).
    """

    class_id: int
    cx: float
    cy: float
    w: float
    h: float
    confidence: float | None = None

    def to_xyxy(self, img_w: int, img_h: int) -> tuple[int, int, int, int]:
        """Convert to absolute (x1, y1, x2, y2) pixel coordinates."""
        abs_cx = self.cx * img_w
        abs_cy = self.cy * img_h
        abs_w = self.w * img_w
        abs_h = self.h * img_h
        x1 = int(abs_cx - abs_w / 2)
        y1 = int(abs_cy - abs_h / 2)
        x2 = int(abs_cx + abs_w / 2)
        y2 = int(abs_cy + abs_h / 2)
        return (max(x1, 0), max(y1, 0), min(x2, img_w), min(y2, img_h))

    @classmethod
    def from_xyxy(
        cls,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        img_w: int,
        img_h: int,
        class_id: int = 0,
    ) -> BBox:
        """Create from absolute pixel (x1, y1, x2, y2)."""
        cx = ((x1 + x2) / 2) / img_w
        cy = ((y1 + y2) / 2) / img_h
        w = (x2 - x1) / img_w
        h = (y2 - y1) / img_h
        return cls(class_id=class_id, cx=cx, cy=cy, w=w, h=h)

    def area(self) -> float:
        """Return normalized area (fraction of total image)."""
        return self.w * self.h

    def aspect_ratio(self) -> float:
        """Return width / height ratio."""
        return self.w / self.h if self.h > 0 else 0.0


def parse_board_id(file_name: str | Path) -> tuple[str, int]:
    """Parse physical board prefix and frame sequence index from a dataset image name.

    Handles both raw names (e.g., ``100000001.jpg``) and augmented stems with suffixes
    (e.g., ``100000001_augbal_12.jpg``). Raises ``ValueError`` when the stem does not
    follow the numeric board+sequence acquisition naming convention.
    """
    stem = Path(file_name).stem
    base_token = stem.split("_", 1)[0]
    if not base_token.isdigit() or len(base_token) <= BOARD_SEQ_DIGITS:
        raise ValueError(
            f"Cannot parse board_id and seq_idx from {file_name!r}: expected numeric prefix "
            f"longer than {BOARD_SEQ_DIGITS} digits, got {base_token!r}"
        )
    board_id = base_token[:-BOARD_SEQ_DIGITS]
    seq_idx = int(base_token[-BOARD_SEQ_DIGITS:])
    return board_id, seq_idx


def read_image(path: Path | str, *, color: bool = True) -> np.ndarray:
    """Read an image from disk.

    Args:
        path: File path.
        color: If True return BGR, else grayscale.

    Returns:
        numpy array (H, W, 3) or (H, W).
    """
    flag = cv2.IMREAD_COLOR if color else cv2.IMREAD_GRAYSCALE
    img = cv2.imread(str(path), flag)
    if img is None:
        raise FileNotFoundError(f"Cannot read image: {path}")
    return img


def write_image(path: Path | str, image: np.ndarray) -> None:
    """Write an image to disk, creating parent directories."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(path), image):
        raise OSError(f"Failed to write image: {path}")


def read_yolo_labels(label_path: Path | str) -> list[BBox]:
    """Parse a YOLO-format .txt label file."""
    bboxes: list[BBox] = []
    path = Path(label_path)
    if not path.exists():
        raise FileNotFoundError(f"YOLO label file not found: {path}")
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            parts = stripped.split()
            if len(parts) < 5:
                raise ValueError(f"Malformed YOLO label at {path}:{lineno}: {stripped!r}")
            class_id = int(parts[0])
            cx, cy, w, h = map(float, parts[1:5])
            conf = float(parts[5]) if len(parts) > 5 else None
            bboxes.append(BBox(class_id=class_id, cx=cx, cy=cy, w=w, h=h, confidence=conf))
    return bboxes


def write_yolo_labels(label_path: Path | str, bboxes: list[BBox]) -> None:
    """Write bboxes to a YOLO-format .txt label file."""
    Path(label_path).parent.mkdir(parents=True, exist_ok=True)
    with open(label_path, "w", encoding="utf-8") as f:
        for b in bboxes:
            line = f"{b.class_id} {b.cx:.6f} {b.cy:.6f} {b.w:.6f} {b.h:.6f}"
            if b.confidence is not None:
                line += f" {b.confidence:.6f}"
            f.write(line + "\n")


def ensure_dir(path: Path | str) -> Path:
    """Create directory (and parents) if it doesn't exist, return Path."""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def resolve_labels_dir(input_dir: Path) -> Path:
    """Return the labels directory inside ``input_dir``."""
    labels_dir = input_dir / "labels"
    if labels_dir.exists():
        return labels_dir
    bbox_dirs = list(input_dir.rglob("*Bounding Boxes*")) + list(input_dir.rglob("*labels*"))
    for d in bbox_dirs:
        if d.is_dir():
            return d
    raise FileNotFoundError(f"No labels directory found inside {input_dir}")


def find_image_label_pairs(input_dir: Path) -> list[tuple[Path, Path]]:
    """Find all (image_path, label_path) pairs in a dataset.

    Handles structured (images/, labels/) and Kaggle-extracted layouts.
    Fails fast if any discovered image lacks a matching label file.
    """
    images_dir = input_dir / "images"
    from src.coco_utils import SUPPORTED_IMAGE_SUFFIXES

    suffixes = tuple(SUPPORTED_IMAGE_SUFFIXES)
    if images_dir.exists():
        image_files = sorted(p for p in images_dir.rglob("*") if p.suffix.lower() in suffixes)
    else:
        image_files = sorted(p for p in input_dir.rglob("*") if p.suffix.lower() in suffixes)

    txt_files = list(input_dir.rglob("*.txt"))
    label_map: dict[str, Path] = {f.stem: f for f in txt_files}

    pairs: list[tuple[Path, Path]] = []
    missing_labels: list[str] = []
    for img_path in image_files:
        if img_path.stem in label_map:
            pairs.append((img_path, label_map[img_path.stem]))
        else:
            missing_labels.append(img_path.name)

    if missing_labels:
        preview = ", ".join(missing_labels[:5])
        raise FileNotFoundError(
            f"Missing YOLO label files for {len(missing_labels)} images under {input_dir} (first 5: {preview})"
        )

    return pairs


def get_default_device() -> str:
    """Return default device depending on CUDA availability."""
    import torch

    return "cuda:0" if torch.cuda.is_available() else "cpu"


def configure_torch_backend() -> None:
    """Configure PyTorch CUDA and CuDNN backends for optimal throughput."""
    import torch

    torch.backends.cudnn.benchmark = True
    torch.backends.cudnn.deterministic = False

    if hasattr(torch.backends, "cuda") and hasattr(torch.backends.cuda, "matmul"):
        torch.backends.cuda.matmul.allow_tf32 = True

    if hasattr(torch.backends, "cudnn") and hasattr(torch.backends.cudnn, "allow_tf32"):
        torch.backends.cudnn.allow_tf32 = True


def seed_all(master_seed: int = DEFAULT_SEED) -> int:
    """Seed Python, NumPy, and PyTorch RNGs from one explicit seed."""
    import random

    import torch

    seed = int(master_seed)
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
    return seed
