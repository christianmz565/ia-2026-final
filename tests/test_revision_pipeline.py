"""Automated verification suite for the Tier 3 scientific revision pipeline.

Tests run cleanly on CPU without GPU checkpoints:
1. Board-grouped 70/15/15 split on all 4,000 real raw labels (zero board/adjacent-frame leakage).
2. Leakage audit on both the legacy leaked split (81/81) and a clean board-grouped split (0/0).
3. Controlled BoxAug shared paste plan (identical coordinates for naive vs. PCT-Net) and fail-fast zero-fallback.
4. Step-matched epoch scaling and train-only class-weights computation/loading.
5. Permissive-floor COCO evaluation, score-floor sensitivity, clean-board false alarms, and validation calibration.
6. Vectorized COCO bootstrap parity with pycocotools + paired board-cluster bootstrap & Holm-Bonferroni.
7. Quantitative CIE Lab Delta E / contrast signal analysis and Figure 1 exact-stats export.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import cv2
import numpy as np
import pytest
from pycocotools.coco import COCO

from src.constants import (
    CLASS_NAMES,
    DEFAULT_SPLIT_RATIOS,
    EVAL_SCORE_FLOOR,
    PROJECT_ROOT,
)
from src.s1_prepare.audit import audit_splits
from src.s1_prepare.class_weights import compute_class_weights, load_train_class_weights
from src.s1_prepare.convert_coco import convert_split
from src.s1_prepare.split import board_grouped_iterative_stratified_split, split_dataset
from src.s2_augments.augmentations.boxaug_libcom import BoxAugPctNetAugmentor, BoxAugPctNetConfig
from src.s2_augments.augmentations.boxaug_standard import BoxAugNaiveAugmentor, BoxAugNaiveConfig
from src.s3_train.common import compute_step_matched_epochs
from src.s4_evaluate.calibrate import calibrate_threshold
from src.s4_evaluate.metrics import compute_metrics
from src.s5_analysis.signal_analysis import analyze_defect_signal
from src.s5_analysis.uncertainty import (
    _extract_per_image_coco_matches,
    compute_map_from_cached_matches,
    holm_bonferroni,
    paired_cluster_bootstrap_and_permutation,
)
from src.utils import BBox, find_image_label_pairs, parse_board_id, write_image, write_yolo_labels


def _make_synthetic_dataset(root: Path, n_boards: int = 12, frames_per_board: int = 2) -> Path:
    """Create a tiny valid multi-board YOLO dataset with all 8 defect classes + clean frames."""
    rng = np.random.default_rng(123)
    img_dir = root / "images"
    lbl_dir = root / "labels"
    img_dir.mkdir(parents=True, exist_ok=True)
    lbl_dir.mkdir(parents=True, exist_ok=True)

    for b_idx in range(n_boards):
        board_prefix = 1000 + b_idx
        for f_idx in range(frames_per_board):
            stem = f"{board_prefix}{f_idx:05d}"
            img = rng.integers(140, 190, size=(128, 256, 3), dtype=np.uint8)
            boxes: list[BBox] = []
            # Leave last frame of every 4th board clean (0 boxes)
            if not (b_idx % 4 == 3 and f_idx == frames_per_board - 1):
                c1 = (b_idx * 2 + f_idx) % len(CLASS_NAMES)
                c2 = (c1 + 1) % len(CLASS_NAMES)
                # Paint contrasting dark patches so signal_analysis gets real contrast
                img[20:44, 30:62] = (60, 50, 40)
                img[64:96, 150:190] = (90, 80, 70)
                boxes.append(BBox.from_xyxy(30, 20, 62, 44, 256, 128, class_id=c1))
                boxes.append(BBox.from_xyxy(150, 64, 190, 96, 256, 128, class_id=c2))
            write_image(img_dir / f"{stem}.jpg", img)
            write_yolo_labels(lbl_dir / f"{stem}.txt", boxes)
    return root


def test_parse_board_id_valid_and_invalid() -> None:
    assert parse_board_id("100000001.jpg") == ("1000", 1)
    assert parse_board_id("images/99900084.jpg") == ("999", 84)
    assert parse_board_id("105600012_augbal_7.jpg") == ("1056", 12)
    with pytest.raises(ValueError):
        parse_board_id("badname.jpg")
    with pytest.raises(ValueError):
        parse_board_id("12345.jpg")


def test_board_grouped_split_real_4000_labels_zero_leakage() -> None:
    raw_dir = PROJECT_ROOT / "partials" / "s1_prepare" / "raw"
    if not raw_dir.exists():
        pytest.skip("Raw dataset not present locally")

    pairs = find_image_label_pairs(raw_dir)
    assert len(pairs) == 4000

    splits = board_grouped_iterative_stratified_split(pairs, DEFAULT_SPLIT_RATIOS, seed=42)
    boards_by_split = {s: {parse_board_id(p.name)[0] for p, _ in s_pairs} for s, s_pairs in splits.items()}

    # Hard zero-leakage checks
    assert boards_by_split["train"].isdisjoint(boards_by_split["valid"])
    assert boards_by_split["train"].isdisjoint(boards_by_split["test"])
    assert boards_by_split["valid"].isdisjoint(boards_by_split["test"])
    assert sum(len(b) for b in boards_by_split.values()) == 81
    assert len(boards_by_split["test"]) >= 10

    # Zero cross-split adjacent frames
    frame_split = {parse_board_id(p.name): s for s, s_pairs in splits.items() for p, _ in s_pairs}
    adj_leaks = sum(
        1
        for (bid, seq), sp in frame_split.items()
        if sp == "test" and (frame_split.get((bid, seq - 1)) == "train" or frame_split.get((bid, seq + 1)) == "train")
    )
    assert adj_leaks == 0


def test_audit_detects_legacy_leakage_and_passes_clean_split(tmp_path: Path) -> None:
    legacy_split = PROJECT_ROOT / "partials" / "s1_prepare_meta" / "split"
    if legacy_split.exists():
        legacy_report = audit_splits(
            split_dir=legacy_split,
            output_path=tmp_path / "legacy_audit.json",
            enforce_zero_leakage=False,
        )
        assert legacy_report["board_overlap"]["train_vs_test"] == 81
        assert legacy_report["test_frames_with_adjacent_train_frame"] == 334
        with pytest.raises(RuntimeError, match="Leakage audit failed"):
            audit_splits(split_dir=legacy_split, output_path=tmp_path / "legacy_fail.json", enforce_zero_leakage=True)

    # Now build a clean board-grouped split and verify 0 leakage + train-only weights
    src_ds = _make_synthetic_dataset(tmp_path / "raw", n_boards=18, frames_per_board=2)
    split_out = tmp_path / "split"
    from src.config import SplitConfig

    split_cfg = SplitConfig(
        ratios={"train": 0.70, "valid": 0.15, "test": 0.15},
        majority_downsample_ratio=0.0,
        manifest_export_path=str(tmp_path / "tracked_manifest.csv"),
    )
    split_dataset(split_cfg, input_dir=src_ds, output_dir=split_out, force=True)
    for sp in ("train", "valid", "test"):
        convert_split(split_out, sp)

    clean_report = audit_splits(
        split_dir=split_out, output_path=tmp_path / "clean_audit.json", enforce_zero_leakage=True
    )
    assert clean_report["total_board_overlap"] == 0
    assert clean_report["test_frames_with_adjacent_train_frame"] == 0
    assert (tmp_path / "tracked_manifest.csv").exists()

    # Train-only class weights + fail-fast loader
    weights = compute_class_weights(split_out, split="train")
    assert len(weights) == len(CLASS_NAMES)
    assert load_train_class_weights(split_out) == weights
    with pytest.raises(FileNotFoundError):
        load_train_class_weights(tmp_path / "missing_split")


def test_controlled_boxaug_identical_coordinates_and_zero_fallback(tmp_path: Path) -> None:
    src_ds = _make_synthetic_dataset(tmp_path / "train_src", n_boards=12, frames_per_board=2)
    # Create an imbalance so minority classes need pasted boxes
    extra_img = cv2.imread(str(src_ds / "images" / "100000000.jpg"))
    assert extra_img is not None
    for idx in range(20):
        stem = f"2000{idx:05d}"
        write_image(src_ds / "images" / f"{stem}.jpg", extra_img)
        write_yolo_labels(src_ds / "labels" / f"{stem}.txt", [BBox.from_xyxy(20, 20, 60, 50, 256, 128, class_id=1)])

    plan_path = tmp_path / "shared_plan.json"
    naive_out = tmp_path / "naive"
    pct_out = tmp_path / "pctnet"

    BoxAugNaiveAugmentor().generate_dataset(
        input_dir=src_ds,
        output_dir=naive_out,
        config=BoxAugNaiveConfig(target_ratio=1 / 3, seed=42, paste_plan_path=str(plan_path)),
    )

    # Mock PCT-Net harmonizer (identity color shift) to verify shared coordinates without downloading weights
    calls = 0

    def _mock_pctnet(comp_img: np.ndarray, comp_mask: np.ndarray) -> np.ndarray:
        nonlocal calls
        calls += 1
        assert comp_mask.shape == comp_img.shape[:2]
        out = comp_img.copy()
        out[comp_mask > 0] = np.clip(out[comp_mask > 0].astype(np.int16) + 2, 0, 255).astype(np.uint8)
        return out

    BoxAugPctNetAugmentor(harmonizer=_mock_pctnet).generate_dataset(
        input_dir=src_ds,
        output_dir=pct_out,
        config=BoxAugPctNetConfig(target_ratio=1 / 3, seed=42, device="cpu", paste_plan_path=str(plan_path)),
    )

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert calls == plan["total_operations"] > 0

    # Verify byte-identical YOLO label files (identical pasted bounding boxes & classes)
    naive_lbls = sorted((naive_out / "train" / "labels").glob("*.txt"))
    pct_lbls = sorted((pct_out / "train" / "labels").glob("*.txt"))
    assert [p.name for p in naive_lbls] == [p.name for p in pct_lbls]
    for nl, pl in zip(naive_lbls, pct_lbls, strict=True):
        assert nl.read_text(encoding="utf-8") == pl.read_text(encoding="utf-8")

    # Verify fail-fast zero-fallback when harmonizer raises
    def _failing_pctnet(comp_img: np.ndarray, comp_mask: np.ndarray) -> np.ndarray:
        raise ValueError("simulated GPU error")

    with pytest.raises(RuntimeError, match="fallback is forbidden"):
        BoxAugPctNetAugmentor(harmonizer=_failing_pctnet).generate_dataset(
            input_dir=src_ds,
            output_dir=tmp_path / "pctnet_fail",
            config=BoxAugPctNetConfig(target_ratio=1 / 3, seed=42, device="cpu", paste_plan_path=str(plan_path)),
        )


def test_step_matched_epochs() -> None:
    assert compute_step_matched_epochs(24, 2000, 2000) == 24
    assert compute_step_matched_epochs(24, 2000, 4000) == 12
    assert compute_step_matched_epochs(100, 2591, 5416) == 48
    assert compute_step_matched_epochs(1, 2000, 5000) == 1


def test_eval_calibration_uncertainty_and_signal_analysis(tmp_path: Path) -> None:
    src_ds = _make_synthetic_dataset(tmp_path / "eval_ds", n_boards=10, frames_per_board=2)
    split_root = tmp_path / "eval_split"
    shutil.copytree(src_ds, split_root / "test")
    gt_path = convert_split(split_root, "test")
    coco_gt_dict = json.loads(gt_path.read_text(encoding="utf-8"))

    # Build two synthetic permissive-floor prediction files (model A stronger than model B)
    preds_a_anns = []
    preds_b_anns = []
    for ann_id, ann in enumerate(coco_gt_dict["annotations"]):
        x, y, w, h = ann["bbox"]
        preds_a_anns.append(
            {
                "id": ann_id,
                "image_id": ann["image_id"],
                "category_id": ann["category_id"],
                "bbox": [x + 1.0, y + 1.0, w, h],
                "area": ann["area"],
                "score": 0.85,
            }
        )
        # Model B misses every 3rd box and has noisier boxes
        if ann_id % 3 != 0:
            preds_b_anns.append(
                {
                    "id": ann_id,
                    "image_id": ann["image_id"],
                    "category_id": ann["category_id"],
                    "bbox": [x + 3.0, y + 2.0, w, h],
                    "area": ann["area"],
                    "score": 0.45,
                }
            )

    # Add low-score false positives including on a clean image
    gt_imgs_with_boxes = {int(a["image_id"]) for a in coco_gt_dict["annotations"]}
    clean_imgs = [int(im["id"]) for im in coco_gt_dict["images"] if int(im["id"]) not in gt_imgs_with_boxes]
    assert len(clean_imgs) > 0
    preds_a_anns.append(
        {
            "id": 9999,
            "image_id": clean_imgs[0],
            "category_id": 0,
            "bbox": [10.0, 10.0, 20.0, 20.0],
            "area": 400.0,
            "score": 0.02,
        }
    )

    pred_a_path = tmp_path / "pred_a.json"
    pred_b_path = tmp_path / "pred_b.json"
    pred_a_path.write_text(json.dumps({**coco_gt_dict, "annotations": preds_a_anns}), encoding="utf-8")
    pred_b_path.write_text(json.dumps({**coco_gt_dict, "annotations": preds_b_anns}), encoding="utf-8")

    # 1. Calibration
    calib_a = calibrate_threshold(pred_a_path, gt_path, output_path=tmp_path / "calib_a.json")
    assert calib_a["val_f1"] > 0.9

    # 2. Permissive-floor metrics + floor sensitivity + clean-board FP
    metrics_a = compute_metrics(
        predictions=pred_a_path,
        ground_truth=gt_path,
        operating_threshold=calib_a["best_threshold"],
        baseline_threshold=0.5,
        output_path=tmp_path / "metrics_a.json",
        force=True,
    )
    assert metrics_a["mAP_50"] > 0.9
    assert set(metrics_a["floor_sensitivity"].keys()) == {"0.001", "0.010", "0.050"}
    assert metrics_a["clean_board_false_alarms"]["clean_image_count"] == len(clean_imgs)
    assert metrics_a["clean_board_false_alarms"]["clean_images_with_fp"] == 0

    # 3. Verify vectorized COCO bootstrap matches pycocotools on unit weights
    coco_gt = COCO(str(gt_path))
    cache_a = _extract_per_image_coco_matches(coco_gt, preds_a_anns, score_floor=EVAL_SCORE_FLOOR)
    img_ids = sorted(int(i) for i in coco_gt.getImgIds())
    vec_50, vec_95 = compute_map_from_cached_matches(cache_a, img_ids, np.ones(len(img_ids), dtype=np.int64))
    assert abs(vec_50 - metrics_a["mAP_50"]) < 1e-3
    assert abs(vec_95 - metrics_a["mAP_50_95"]) < 1e-3

    # 4. Paired board-cluster bootstrap + permutation
    boot = paired_cluster_bootstrap_and_permutation(
        coco_gt,
        preds_a_anns,
        preds_b_anns,
        thr_a=calib_a["best_threshold"],
        thr_b=0.30,
        cluster_level="board",
        num_resamples=100,
        num_permutations=100,
        seed=42,
    )
    assert boot["delta_mAP_50"]["delta"] > 0.0
    assert boot["delta_f1"]["delta"] > 0.0
    assert holm_bonferroni([0.01, 0.04, 0.20]) == [0.03, 0.08, 0.2]

    # 5. Signal analysis
    sig = analyze_defect_signal(split_dir=split_root / "test", output_path=tmp_path / "signal.json")
    assert any(info["count"] > 0 and info["delta_e76_median"] > 10.0 for info in sig["per_class"].values())


def test_cli_flag_parsing_and_coercion() -> None:
    from src.cli import _coerce_for_target, _parse_section_flags

    parsed = _parse_section_flags(
        "s3_train",
        ["seeds=42,43,44", "augments=baseline,boxaug_naive", "yolo26.epochs=100", "step_match_epochs=true"],
    )
    assert parsed == {
        "seeds": [42, 43, 44],
        "augments": ["baseline", "boxaug_naive"],
        "yolo26": {"epochs": 100},
        "step_match_epochs": True,
    }
    assert _coerce_for_target([42, 43, 44], 42) == [42]
    assert _coerce_for_target([42, 43, 44], "42,43") == [42, 43]
    with pytest.raises(ValueError, match="expected key=value"):
        _parse_section_flags("s3_train", ["malformed_token"])


def test_faceted_loss_figure_renders(tmp_path: Path) -> None:
    from src.s5_analysis.figures import _fig_training_curves_loss, _fig_training_curves_map

    history = {
        "cascade_rcnn/baseline/seed_42": [
            {"epoch": 1, "train_loss": 0.9, "val_mAP_50": 0.42},
            {"epoch": 2, "train_loss": 0.5, "val_mAP_50": 0.58},
        ],
        "cascade_rcnn/baseline/seed_43": [
            {"epoch": 1, "train_loss": 0.95, "val_mAP_50": 0.40},
            {"epoch": 2, "train_loss": 0.55, "val_mAP_50": 0.56},
        ],
        "rf_detr/baseline/seed_42": [
            {"epoch": 1, "train_loss": 5.2, "val_mAP_50": 0.50},
            {"epoch": 2, "train_loss": 3.8, "val_mAP_50": 0.65},
        ],
        "yolo26/baseline/seed_42": [
            {"epoch": 1, "train_loss": 2.4, "val_mAP_50": 0.45},
            {"epoch": 2, "train_loss": 1.6, "val_mAP_50": 0.61},
        ],
    }
    loss_outputs = _fig_training_curves_loss(history, tmp_path, dpi=100)
    map_outputs = _fig_training_curves_map(history, tmp_path, dpi=100)
    assert len(loss_outputs) == 2
    assert len(map_outputs) == 2
    for path in [*loss_outputs, *map_outputs]:
        assert path.exists() and path.stat().st_size > 1000
