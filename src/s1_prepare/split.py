"""Split dataset into train / valid / test partitions using board-grouped iterative stratification.

Grouping strictly by physical board prefix (parsed from the acquisition filename) prevents
adjacent line-scan frames from the same physical timber plank from leaking across splits.

Standalone usage:
    uv run python -m src.s1_prepare.split [--input-dir PATH] [--seed 42]
"""

from __future__ import annotations

import csv
import json
import random
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import structlog
from tqdm import tqdm

from src.caching import config_fingerprint, run_cached_step
from src.config import SplitConfig
from src.constants import (
    CLASS_NAMES,
    MAJORITY_CLASS_IDS,
    MANIFESTS_DIR,
    NUM_CLASSES,
    SPLIT_DATASET,
    SPLIT_MANIFEST_FILENAME,
    TRAIN_SPLIT,
)
from src.utils import find_image_label_pairs, parse_board_id, read_yolo_labels

logger = structlog.get_logger(__name__)


def _board_split_loss(
    cur_cls: np.ndarray,
    target_cls: np.ndarray,
    cur_imgs: np.ndarray,
    target_imgs: np.ndarray,
    cur_boards: np.ndarray,
    target_boards: np.ndarray,
) -> float:
    """Weighted relative squared discrepancy across classes, images, and board counts."""
    cls_err = np.sum(((cur_cls - target_cls) / np.maximum(target_cls, 1.0)) ** 2)
    img_err = 2.0 * float(np.sum(((cur_imgs - target_imgs) / np.maximum(target_imgs, 1.0)) ** 2))
    brd_err = 1.5 * float(np.sum(((cur_boards - target_boards) / np.maximum(target_boards, 1.0)) ** 2))
    return float(cls_err) + img_err + brd_err


def board_grouped_iterative_stratified_split(
    pairs: list[tuple[Path, Path]],
    ratios: dict[str, float],
    seed: int = 42,
) -> dict[str, list[tuple[Path, Path]]]:
    """Partition image-label pairs by physical board using iterative stratification + 2-opt refinement.

    Guarantees zero board overlap across splits and enforces positive representation of
    every dataset class in every split whenever enough distinct boards exist.
    """
    if not pairs:
        raise ValueError("Cannot split an empty list of image-label pairs")

    rng = random.Random(seed * 31 + 0)
    split_names = list(ratios.keys())
    num_splits = len(split_names)
    split_ratios = np.array([ratios[s] for s in split_names], dtype=float)
    if abs(float(split_ratios.sum()) - 1.0) >= 1e-6:
        raise ValueError(f"Split ratios must sum to 1.0, got {float(split_ratios.sum())}")

    # Group pairs by physical board prefix
    board_pairs: dict[str, list[tuple[Path, Path]]] = defaultdict(list)
    board_cls_map: dict[str, np.ndarray] = {}
    for img_p, lbl_p in pairs:
        board_id, _ = parse_board_id(img_p.name)
        board_pairs[board_id].append((img_p, lbl_p))
        if board_id not in board_cls_map:
            board_cls_map[board_id] = np.zeros(NUM_CLASSES, dtype=int)
        for box in read_yolo_labels(lbl_p):
            if not 0 <= box.class_id < NUM_CLASSES:
                raise ValueError(f"class_id {box.class_id} out of range in {lbl_p}")
            board_cls_map[board_id][box.class_id] += 1

    board_ids = sorted(board_pairs.keys())
    num_boards = len(board_ids)
    if num_boards < num_splits:
        raise ValueError(f"Board-grouped split requires at least {num_splits} distinct boards, found {num_boards}")

    B_cls = np.array([board_cls_map[b] for b in board_ids], dtype=float)
    B_imgs = np.array([len(board_pairs[b]) for b in board_ids], dtype=float)

    total_cls = B_cls.sum(axis=0)
    total_imgs = float(B_imgs.sum())
    target_cls = np.outer(split_ratios, total_cls)
    target_imgs = split_ratios * total_imgs
    target_boards = split_ratios * num_boards

    cur_cls = np.zeros((num_splits, NUM_CLASSES), dtype=float)
    cur_imgs = np.zeros(num_splits, dtype=float)
    cur_boards = np.zeros(num_splits, dtype=float)
    assignments: dict[int, int] = {}
    unassigned = set(range(num_boards))

    # Stage 1: Sechidis-style greedy iterative stratification at board granularity
    while unassigned:
        unassigned_list = sorted(unassigned)
        rem_cls = B_cls[unassigned_list].sum(axis=0)
        pos_classes = np.where(rem_cls > 0)[0]
        if len(pos_classes) == 0:
            break

        rarest_class = int(pos_classes[np.argmin(rem_cls[pos_classes])])
        candidates = [idx for idx in unassigned_list if B_cls[idx, rarest_class] > 0]
        candidates.sort(key=lambda idx: (-B_cls[idx, rarest_class], -B_imgs[idx], idx))

        for b_idx in candidates:
            if b_idx not in unassigned:
                continue
            order = list(range(num_splits))
            rng.shuffle(order)

            best_s = -1
            best_key = (-float("inf"), -float("inf"), -float("inf"))
            present_classes = np.where(B_cls[b_idx] > 0)[0]
            for s_idx in order:
                rarest_rel = (target_cls[s_idx, rarest_class] - cur_cls[s_idx, rarest_class]) / max(
                    target_cls[s_idx, rarest_class], 1.0
                )
                rarest_abs = target_cls[s_idx, rarest_class] - cur_cls[s_idx, rarest_class]
                mean_rel = float(
                    np.mean(
                        [
                            (target_cls[s_idx, c] - cur_cls[s_idx, c]) / max(target_cls[s_idx, c], 1.0)
                            for c in present_classes
                        ]
                    )
                )
                key = (round(rarest_rel, 6), rarest_abs, mean_rel)
                if key > best_key:
                    best_key = key
                    best_s = s_idx

            assignments[b_idx] = best_s
            cur_cls[best_s] += B_cls[b_idx]
            cur_imgs[best_s] += B_imgs[b_idx]
            cur_boards[best_s] += 1.0
            unassigned.remove(b_idx)

    # Assign any all-clean boards (zero annotations) by largest image deficit ratio
    for b_idx in sorted(unassigned):
        best_s = int(np.argmax((target_imgs - cur_imgs) / np.maximum(target_imgs, 1.0)))
        assignments[b_idx] = best_s
        cur_imgs[best_s] += B_imgs[b_idx]
        cur_boards[best_s] += 1.0

    # Stage 2: Deterministic local refinement (single-board moves + pairwise board swaps)
    present_global_classes = np.where(total_cls > 0)[0]

    def _valid_state(cls_arr: np.ndarray, brd_arr: np.ndarray) -> bool:
        if np.any(brd_arr < 1.0):
            return False
        for c in present_global_classes:
            if int(np.sum(B_cls[:, c] > 0)) >= num_splits and np.any(cls_arr[:, c] <= 0.0):
                return False
        return True

    current_loss = _board_split_loss(cur_cls, target_cls, cur_imgs, target_imgs, cur_boards, target_boards)
    improved = True
    while improved:
        improved = False
        # Try single-board moves
        for b_idx in range(num_boards):
            src = assignments[b_idx]
            if cur_boards[src] <= 1.0:
                continue
            for dst in range(num_splits):
                if dst == src:
                    continue
                cur_cls[src] -= B_cls[b_idx]
                cur_cls[dst] += B_cls[b_idx]
                cur_imgs[src] -= B_imgs[b_idx]
                cur_imgs[dst] += B_imgs[b_idx]
                cur_boards[src] -= 1.0
                cur_boards[dst] += 1.0

                cand_loss = _board_split_loss(cur_cls, target_cls, cur_imgs, target_imgs, cur_boards, target_boards)
                if cand_loss + 1e-9 < current_loss and _valid_state(cur_cls, cur_boards):
                    assignments[b_idx] = dst
                    current_loss = cand_loss
                    improved = True
                    break

                cur_cls[src] += B_cls[b_idx]
                cur_cls[dst] -= B_cls[b_idx]
                cur_imgs[src] += B_imgs[b_idx]
                cur_imgs[dst] -= B_imgs[b_idx]
                cur_boards[src] += 1.0
                cur_boards[dst] -= 1.0

        # Try pairwise board swaps across different splits
        for i in range(num_boards):
            si = assignments[i]
            for j in range(i + 1, num_boards):
                sj = assignments[j]
                if si == sj:
                    continue
                delta_cls = B_cls[j] - B_cls[i]
                delta_img = B_imgs[j] - B_imgs[i]
                cur_cls[si] += delta_cls
                cur_cls[sj] -= delta_cls
                cur_imgs[si] += delta_img
                cur_imgs[sj] -= delta_img

                cand_loss = _board_split_loss(cur_cls, target_cls, cur_imgs, target_imgs, cur_boards, target_boards)
                if cand_loss + 1e-9 < current_loss and _valid_state(cur_cls, cur_boards):
                    assignments[i] = sj
                    assignments[j] = si
                    si = sj
                    current_loss = cand_loss
                    improved = True
                else:
                    cur_cls[si] -= delta_cls
                    cur_cls[sj] += delta_cls
                    cur_imgs[si] -= delta_img
                    cur_imgs[sj] += delta_img

    result: dict[str, list[tuple[Path, Path]]] = {s: [] for s in split_names}
    boards_per_split: dict[str, set[str]] = {s: set() for s in split_names}
    for b_idx, b_id in enumerate(board_ids):
        split_name = split_names[assignments[b_idx]]
        boards_per_split[split_name].add(b_id)
        result[split_name].extend(sorted(board_pairs[b_id], key=lambda pair: pair[0].name))

    # Hard zero-leakage assertion across all split pairs
    for idx_a, s_a in enumerate(split_names):
        for s_b in split_names[idx_a + 1 :]:
            overlap = boards_per_split[s_a] & boards_per_split[s_b]
            if overlap:
                raise RuntimeError(f"Board leakage detected between {s_a!r} and {s_b!r}: {sorted(overlap)}")

    logger.info(
        "board_grouped_split_assigned",
        boards_per_split={s: len(b) for s, b in boards_per_split.items()},
        images_per_split={s: len(p) for s, p in result.items()},
        refinement_loss=round(current_loss, 6),
    )
    return result


def _write_split_manifest(
    manifest_rows: list[dict[str, Any]],
    output_dir: Path,
    tracked_manifest_path: Path | None,
) -> Path:
    """Write deterministic CSV split manifest to split dir and tracked repo manifest path."""
    fieldnames = [
        "file_name",
        "board_id",
        "seq_idx",
        "split",
        "retained_after_downsample",
        "is_clean",
        "num_boxes",
        "class_counts_json",
    ]
    manifest_rows.sort(key=lambda r: (r["split"], r["board_id"], r["seq_idx"], r["file_name"]))
    split_manifest = output_dir / SPLIT_MANIFEST_FILENAME
    split_manifest.parent.mkdir(parents=True, exist_ok=True)
    with open(split_manifest, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(manifest_rows)

    if tracked_manifest_path is not None:
        tracked_manifest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(split_manifest, tracked_manifest_path)
        logger.info("split_manifest_exported", split_manifest=str(split_manifest), tracked=str(tracked_manifest_path))
    return split_manifest


def split_dataset(
    config: SplitConfig | None = None,
    input_dir: Path | str | None = None,
    output_dir: Path | str | None = None,
    force: bool = False,
) -> Path:
    """Split preprocessed dataset into train/valid/test with board-grouped stratification."""
    config = config or SplitConfig()
    if input_dir is None:
        raise ValueError("split_dataset requires an explicit input_dir")
    resolved_input = Path(input_dir)
    resolved_output = Path(output_dir or SPLIT_DATASET)

    def _split() -> Path:
        pairs = find_image_label_pairs(resolved_input)
        if not pairs:
            raise FileNotFoundError(f"No images found in {resolved_input}")

        if not config.group_by_board:
            raise ValueError(
                "Un-grouped image-level splitting is disabled to prevent board leakage; set group_by_board=True."
            )

        logger.info(
            "splitting_dataset",
            total_images=len(pairs),
            ratios=config.ratios,
            seed=config.seed,
            group_by_board=config.group_by_board,
            input_dir=str(resolved_input),
        )

        split_pairs = board_grouped_iterative_stratified_split(
            pairs=pairs,
            ratios=config.ratios,
            seed=config.seed,
        )

        dropped_names: set[str] = set()
        if TRAIN_SPLIT in split_pairs and config.majority_downsample_ratio > 0.0:
            train_pairs = split_pairs[TRAIN_SPLIT]
            rng = random.Random(config.seed * 31 + 1)
            pure_majority_train: list[tuple[Path, Path]] = []
            retained_train: list[tuple[Path, Path]] = []

            for img_p, lbl_p in train_pairs:
                boxes = read_yolo_labels(lbl_p)
                if boxes and all(b.class_id in MAJORITY_CLASS_IDS for b in boxes):
                    pure_majority_train.append((img_p, lbl_p))
                else:
                    retained_train.append((img_p, lbl_p))

            rng.shuffle(pure_majority_train)
            num_to_drop = int(round(len(pure_majority_train) * config.majority_downsample_ratio))
            dropped_pairs = pure_majority_train[:num_to_drop]
            kept_majority = pure_majority_train[num_to_drop:]
            dropped_names = {img_p.name for img_p, _ in dropped_pairs}

            split_pairs[TRAIN_SPLIT] = retained_train + kept_majority
            logger.info(
                "majority_downsample_complete",
                split=TRAIN_SPLIT,
                initial_pure_majority=len(pure_majority_train),
                dropped=num_to_drop,
                retained_majority=len(kept_majority),
                retained_other=len(retained_train),
                final_train_count=len(split_pairs[TRAIN_SPLIT]),
            )

        # Clean stale split subdirectories before writing
        for split_name in split_pairs:
            split_root = resolved_output / split_name
            if split_root.exists():
                shutil.rmtree(split_root)

        manifest_rows: list[dict[str, Any]] = []
        for split_name, s_pairs in split_pairs.items():
            split_images = resolved_output / split_name / "images"
            split_labels = resolved_output / split_name / "labels"
            split_images.mkdir(parents=True, exist_ok=True)
            split_labels.mkdir(parents=True, exist_ok=True)

            background = 0
            for img_path, label_path in tqdm(s_pairs, desc=f"Writing {split_name} split", unit="img"):
                shutil.copy2(img_path, split_images / img_path.name)
                shutil.copy2(label_path, split_labels / img_path.with_suffix(".txt").name)
                boxes = read_yolo_labels(label_path)
                if not boxes:
                    background += 1
                counts: dict[str, int] = {}
                for b in boxes:
                    cname = CLASS_NAMES[b.class_id]
                    counts[cname] = counts.get(cname, 0) + 1
                board_id, seq_idx = parse_board_id(img_path.name)
                manifest_rows.append(
                    {
                        "file_name": img_path.name,
                        "board_id": board_id,
                        "seq_idx": seq_idx,
                        "split": split_name,
                        "retained_after_downsample": True,
                        "is_clean": len(boxes) == 0,
                        "num_boxes": len(boxes),
                        "class_counts_json": json.dumps(counts, sort_keys=True),
                    }
                )

            logger.info("split_complete", split=split_name, count=len(s_pairs), background_images=background)

        # Record downsampled pure-majority train frames in manifest for full provenance
        if dropped_names:
            pair_lookup = {img_p.name: (img_p, lbl_p) for img_p, lbl_p in pairs}
            for fname in sorted(dropped_names):
                img_path, label_path = pair_lookup[fname]
                boxes = read_yolo_labels(label_path)
                counts = {}
                for b in boxes:
                    cname = CLASS_NAMES[b.class_id]
                    counts[cname] = counts.get(cname, 0) + 1
                board_id, seq_idx = parse_board_id(fname)
                manifest_rows.append(
                    {
                        "file_name": fname,
                        "board_id": board_id,
                        "seq_idx": seq_idx,
                        "split": TRAIN_SPLIT,
                        "retained_after_downsample": False,
                        "is_clean": len(boxes) == 0,
                        "num_boxes": len(boxes),
                        "class_counts_json": json.dumps(counts, sort_keys=True),
                    }
                )

        tracked_path = (
            Path(config.manifest_export_path)
            if config.manifest_export_path
            else MANIFESTS_DIR / SPLIT_MANIFEST_FILENAME
        )
        _write_split_manifest(manifest_rows, resolved_output, tracked_path)

        return resolved_output

    return run_cached_step(
        step_name="split",
        target_path=resolved_output / SPLIT_MANIFEST_FILENAME,
        fn=_split,
        force=force,
        loader=lambda p: p.parent,
        fingerprint=config_fingerprint(config),
    )


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=SplitConfig,
        run_fn=lambda cfg: split_dataset(cfg),
        description="Split dataset into board-grouped train/valid/test partitions",
    )
