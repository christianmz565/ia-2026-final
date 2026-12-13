"""Dataset leakage, board-grouping, near-duplicate, and clean-board census audit.

Verifies:
1. Physical board overlap across train/valid/test splits.
2. Cross-split adjacent sequence frames (seq +/- 1 on the same board).
3. Exact MD5 duplicates across all images.
4. Perceptual 64-bit dHash cross-split near-duplicates (Hamming <= threshold).
5. Per-split clean (defect-free) image counts and per-class box/image/board supports.

Standalone usage:
    uv run python -m src.s1_prepare.audit [--split-dir PATH] [--images-root PATH]
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import structlog
from pydantic import BaseModel, Field

from src.constants import (
    CLASS_NAMES,
    LEAKAGE_AUDIT_FILENAME,
    NEAR_DUPLICATE_DHASH_SIZE,
    NEAR_DUPLICATE_HAMMING_THRESHOLD,
    SPLIT_DATASET,
    SPLITS,
)
from src.utils import parse_board_id

logger = structlog.get_logger(__name__)


def _compute_dhash_u64(img_path: Path, hash_size: int = NEAR_DUPLICATE_DHASH_SIZE) -> np.uint64:
    """Compute a 64-bit horizontal gradient difference hash (dHash) for an image."""
    gray = cv2.imread(str(img_path), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise FileNotFoundError(f"Cannot read image for dHash: {img_path}")
    resized = cv2.resize(gray, (hash_size + 1, hash_size), interpolation=cv2.INTER_AREA)
    bits = (resized[:, 1:] > resized[:, :-1]).astype(np.uint8).ravel()
    packed = np.packbits(bits)
    return packed.view(np.uint64)[0]


def _popcount_u64_array(xor_vals: np.ndarray) -> np.ndarray:
    """Vectorized bit-count over a 1-D uint64 array."""
    byte_view = xor_vals.view(np.uint8).reshape(-1, 8)
    return np.unpackbits(byte_view, axis=1).sum(axis=1)


def _locate_image_file(split_dir: Path, split: str, rel_file_name: str, images_root: Path | None) -> Path | None:
    """Resolve image path inside split dir or an external raw/processed image root."""
    candidate = split_dir / split / rel_file_name
    if candidate.exists():
        return candidate
    if images_root is not None:
        base_name = Path(rel_file_name).name
        direct = images_root / "images" / base_name
        if direct.exists():
            return direct
        matches = list(images_root.rglob(base_name))
        if matches:
            return matches[0]
    return None


def audit_splits(
    split_dir: Path | str | None = None,
    output_path: Path | str | None = None,
    images_root: Path | str | None = None,
    enforce_zero_leakage: bool = True,
) -> dict[str, Any]:
    """Run comprehensive split independence, near-duplicate, and support audit.

    Reads ``_annotations.coco.json`` from ``train``, ``valid``, and ``test`` under
    ``split_dir``. When ``enforce_zero_leakage=True``, raises ``RuntimeError`` if any
    board overlaps across splits.
    """
    resolved_split_dir = Path(split_dir or SPLIT_DATASET)
    resolved_images_root = Path(images_root) if images_root else None
    resolved_output = Path(output_path or (resolved_split_dir / LEAKAGE_AUDIT_FILENAME))

    boards_by_split: dict[str, set[str]] = {}
    frame_lookup: dict[tuple[str, int], str] = {}
    split_summary: dict[str, Any] = {}
    per_split_image_paths: dict[str, list[tuple[str, Path]]] = {}

    for sp in SPLITS:
        coco_path = resolved_split_dir / sp / "_annotations.coco.json"
        if not coco_path.exists():
            raise FileNotFoundError(f"COCO annotation file not found for split {sp!r}: {coco_path}")
        coco = json.loads(coco_path.read_text(encoding="utf-8"))
        cat_map = {int(c["id"]): str(c["name"]) for c in coco["categories"]}

        anns_by_img: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for ann in coco["annotations"]:
            anns_by_img[int(ann["image_id"])].append(ann)

        boards: set[str] = set()
        clean_count = 0
        class_boxes: Counter[str] = Counter()
        class_images: dict[str, set[int]] = defaultdict(set)
        class_boards: dict[str, set[str]] = defaultdict(set)
        img_paths: list[tuple[str, Path]] = []

        for im in coco["images"]:
            fname = str(im["file_name"])
            img_id = int(im["id"])
            board_id, seq_idx = parse_board_id(fname)
            boards.add(board_id)
            frame_lookup[(board_id, seq_idx)] = sp

            anns = anns_by_img.get(img_id, [])
            if not anns:
                clean_count += 1
            for ann in anns:
                cname = cat_map[int(ann["category_id"])]
                class_boxes[cname] += 1
                class_images[cname].add(img_id)
                class_boards[cname].add(board_id)

            resolved_img = _locate_image_file(resolved_split_dir, sp, fname, resolved_images_root)
            if resolved_img is not None:
                img_paths.append((Path(fname).name, resolved_img))

        boards_by_split[sp] = boards
        per_split_image_paths[sp] = img_paths
        split_summary[sp] = {
            "num_boards": len(boards),
            "num_images": len(coco["images"]),
            "num_clean_images": clean_count,
            "clean_fraction": round(clean_count / max(len(coco["images"]), 1), 4),
            "num_annotations": len(coco["annotations"]),
            "per_class_support": {
                cname: {
                    "boxes": int(class_boxes[cname]),
                    "images": len(class_images[cname]),
                    "boards": len(class_boards[cname]),
                }
                for cname in CLASS_NAMES
            },
        }

    # Board overlap across every split pair
    board_overlap: dict[str, int] = {}
    for idx_a, s_a in enumerate(SPLITS):
        for s_b in SPLITS[idx_a + 1 :]:
            board_overlap[f"{s_a}_vs_{s_b}"] = len(boards_by_split[s_a] & boards_by_split[s_b])
    total_board_overlap = sum(board_overlap.values())

    # Adjacent frame check (seq +/- 1 on the same board across different splits)
    cross_split_adjacent_test = 0
    for (board_id, seq_idx), sp in frame_lookup.items():
        if sp != "test":
            continue
        if any(frame_lookup.get((board_id, seq_idx + delta)) == "train" for delta in (-1, 1)):
            cross_split_adjacent_test += 1

    # Exact MD5 and 64-bit dHash cross-split near-duplicate audit
    md5_seen: dict[str, list[tuple[str, str]]] = defaultdict(list)
    hashes_by_split: dict[str, tuple[list[str], np.ndarray]] = {}
    for sp in SPLITS:
        names: list[str] = []
        hashes: list[np.uint64] = []
        for base_name, path in per_split_image_paths[sp]:
            digest = hashlib.md5(path.read_bytes()).hexdigest()
            md5_seen[digest].append((sp, base_name))
            names.append(base_name)
            hashes.append(_compute_dhash_u64(path))
        hashes_by_split[sp] = (names, np.array(hashes, dtype=np.uint64))

    exact_duplicate_groups = [entries for entries in md5_seen.values() if len(entries) > 1]
    cross_split_exact_dups = [entries for entries in exact_duplicate_groups if len({sp for sp, _ in entries}) > 1]

    near_duplicate_pairs: dict[str, dict[str, Any]] = {}
    for idx_a, s_a in enumerate(SPLITS):
        names_a, arr_a = hashes_by_split[s_a]
        for s_b in SPLITS[idx_a + 1 :]:
            names_b, arr_b = hashes_by_split[s_b]
            if len(arr_a) == 0 or len(arr_b) == 0:
                near_duplicate_pairs[f"{s_a}_vs_{s_b}"] = {
                    "checked": False,
                    "pairs_le_threshold": 0,
                    "min_hamming_distance": None,
                }
                continue
            min_dist = 64
            close_pairs: list[dict[str, Any]] = []
            for i_a, h_a in enumerate(arr_a):
                dists = _popcount_u64_array(np.bitwise_xor(h_a, arr_b))
                cur_min = int(dists.min())
                if cur_min < min_dist:
                    min_dist = cur_min
                matches = np.where(dists <= NEAR_DUPLICATE_HAMMING_THRESHOLD)[0]
                for i_b in matches:
                    close_pairs.append(
                        {
                            s_a: names_a[i_a],
                            s_b: names_b[int(i_b)],
                            "hamming_distance": int(dists[int(i_b)]),
                        }
                    )
            near_duplicate_pairs[f"{s_a}_vs_{s_b}"] = {
                "checked": True,
                "threshold": NEAR_DUPLICATE_HAMMING_THRESHOLD,
                "pairs_le_threshold": len(close_pairs),
                "min_hamming_distance": min_dist,
                "examples": close_pairs[:10],
            }

    report: dict[str, Any] = {
        "split_dir": str(resolved_split_dir),
        "grouping_granularity": "physical_board_prefix (stem[:-5])",
        "splits": split_summary,
        "board_overlap": board_overlap,
        "total_board_overlap": total_board_overlap,
        "test_frames_with_adjacent_train_frame": cross_split_adjacent_test,
        "exact_md5_duplicate_groups": len(exact_duplicate_groups),
        "cross_split_exact_md5_duplicates": len(cross_split_exact_dups),
        "cross_split_near_duplicates_dhash64": near_duplicate_pairs,
    }

    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    resolved_output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    logger.info(
        "leakage_audit_complete",
        output=str(resolved_output),
        total_board_overlap=total_board_overlap,
        adjacent_test_train=cross_split_adjacent_test,
        cross_split_exact_dups=len(cross_split_exact_dups),
    )

    if enforce_zero_leakage and total_board_overlap > 0:
        raise RuntimeError(
            f"Leakage audit failed: detected {total_board_overlap} overlapping boards across splits ({board_overlap})"
        )

    return report


class AuditConfig(BaseModel):
    """Configuration for standalone split leakage and near-duplicate audit."""

    split_dir: str = Field(default="", description="Split root containing train/valid/test COCO JSONs")
    images_root: str = Field(default="", description="Optional external image root for dHash/MD5 audit")
    output_path: str = Field(default="", description="Optional destination JSON path")
    enforce_zero_leakage: bool = Field(default=True, description="Raise error if any board overlaps splits")


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=AuditConfig,
        run_fn=lambda cfg: audit_splits(
            split_dir=cfg.split_dir or None,
            output_path=cfg.output_path or None,
            images_root=cfg.images_root or None,
            enforce_zero_leakage=cfg.enforce_zero_leakage,
        ),
        description="Audit dataset splits for board leakage, near-duplicates, and class supports",
    )
