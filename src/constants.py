"""Centralized constants for paths, dataset metadata, and shared protocol values."""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PARTIALS_DIR = PROJECT_ROOT / "partials"
MANIFESTS_DIR = PROJECT_ROOT / "manifests"

S1_OUTPUT = PARTIALS_DIR / "s1_prepare"
S2_OUTPUT = PARTIALS_DIR / "s2_augments"
S3_OUTPUT = PARTIALS_DIR / "s3_train"
S4_OUTPUT = PARTIALS_DIR / "s4_evaluate"
S5_OUTPUT = PARTIALS_DIR / "s5_analysis"
S6_OUTPUT = PARTIALS_DIR / "s6_predict"

RAW_DATASET = S1_OUTPUT / "raw"
PROCESSED_DATASET = S1_OUTPUT / "processed"
SPLIT_DATASET = S1_OUTPUT / "split"

AUGMENTED_DIR = S2_OUTPUT / "augmented"

# Standardized artifact filenames (shared across pipeline stages)
SPLIT_MANIFEST_FILENAME = "split_manifest.csv"
LEAKAGE_AUDIT_FILENAME = "leakage_audit.json"
CLASS_WEIGHTS_FILENAME = "class_weights.json"
PASTE_PLAN_FILENAME = "boxaug_paste_plan.json"
AUGMENTATION_STATS_FILENAME = "augmentation_stats.json"
AUGMENTATION_SUMMARY_FILENAME = "augmentation_summary.json"
HARMONIZATION_MANIFEST_FILENAME = "harmonization_manifest.json"
CALIBRATION_FILENAME = "calibration.json"
COMPLEXITY_FILENAME = "model_complexity.json"
LATENCY_FILENAME = "latency_benchmark.json"
UNCERTAINTY_FILENAME = "uncertainty_report.json"
SIGNAL_ANALYSIS_FILENAME = "signal_analysis.json"

KAGGLE_DATASET = "nomihsa965/large-scale-image-dataset-of-wood-surface-defects"

CLASS_NAMES: list[str] = [
    "Quartzity",
    "Live_Knot",
    "Marrow",
    "resin",
    "Dead_Knot",
    "knot_with_crack",
    "Knot_missing",
    "Crack",
]

NUM_CLASSES = len(CLASS_NAMES)

CLASS_TO_ID: dict[str, int] = {name: idx for idx, name in enumerate(CLASS_NAMES)}
ID_TO_CLASS: dict[int, str] = {idx: name for name, idx in CLASS_TO_ID.items()}

# Paper-facing display labels. Raw CLASS_NAMES ids stay load-bearing
# (YOLO data.yaml, COCO categories, label files); only figure rendering
# and prose-facing text use these.
CLASS_DISPLAY_NAMES: dict[str, str] = {
    "Quartzity": "Quartzite",
    "Live_Knot": "Live Knot",
    "Marrow": "Marrow",
    "resin": "Resin",
    "Dead_Knot": "Dead Knot",
    "knot_with_crack": "Knot with Crack",
    "Knot_missing": "Missing Knot",
    "Crack": "Crack",
}


def display_name(raw: str) -> str:
    """Return the paper-facing display label for a known dataset class id."""
    if raw not in CLASS_DISPLAY_NAMES:
        raise KeyError(f"Unknown dataset class name {raw!r}; expected one of {sorted(CLASS_DISPLAY_NAMES)}")
    return CLASS_DISPLAY_NAMES[raw]


TRAIN_SPLIT = "train"
VALID_SPLIT = "valid"
TEST_SPLIT = "test"

SPLITS: list[str] = [TRAIN_SPLIT, VALID_SPLIT, TEST_SPLIT]

# Board-grouped split ratios (70/15/15 yields 12 independent test boards
# and ~2-3x larger rare-class test supports than 80/10/10).
BOARD_SEQ_DIGITS = 5
DEFAULT_SPLIT_RATIOS: dict[str, float] = {
    TRAIN_SPLIT: 0.70,
    VALID_SPLIT: 0.15,
    TEST_SPLIT: 0.15,
}

# Reproducibility & multi-seed protocol
DEFAULT_SEED = 42
DEFAULT_SEEDS: tuple[int, ...] = (42, 43, 44)

# Core 3 x 4 experimental matrix
DEFAULT_MODELS: tuple[str, ...] = ("rf_detr", "cascade_rcnn", "yolo26")
DEFAULT_AUGMENTS: tuple[str, ...] = (
    "baseline",
    "albumentations_balanced",
    "boxaug_naive",
    "boxaug_pctnet",
)
DEFAULT_OFFLINE_AUGMENTS: tuple[str, ...] = (
    "albumentations_balanced",
    "boxaug_naive",
    "boxaug_pctnet",
)

TARGET_IMG_WIDTH = 960
TARGET_IMG_HEIGHT = 384

# Effective-number class weighting hyperparameter (Cui et al., 2019)
EFFECTIVE_NUMBER_BETA = 0.999

# Majority classes (Live_Knot and Dead_Knot, accounting for ~77% of labels)
MAJORITY_CLASS_IDS: set[int] = {1, 4}

# Label filtering parameters post-downscaling
MIN_ABSOLUTE_DIM_PX = 2.0
MIN_LABEL_AREA_PX = 12.0
MIN_ELONGATED_DIM_PX = 6.0

# Preprocessing & Split balancing
DEFAULT_MAJORITY_DOWNSAMPLE_RATIO = 0.35

# Near-duplicate perceptual hashing thresholds
NEAR_DUPLICATE_DHASH_SIZE = 8
NEAR_DUPLICATE_HAMMING_THRESHOLD = 4

# Converged training defaults
DEFAULT_CASCADE_EPOCHS = 24  # Canonical MMDetection 2x schedule (milestones at 16, 22)
DEFAULT_YOLO_EPOCHS = 100  # Canonical Ultralytics budget
DEFAULT_RFDETR_EPOCHS = 50  # RF-DETR fine-tuning ceiling (early stops ~19-23)
DEFAULT_PATIENCE = 12  # RF-DETR early stopping patience
DEFAULT_CASCADE_PATIENCE = 8
DEFAULT_YOLO_PATIENCE = 25
DEFAULT_EARLY_STOP_MIN_DELTA = 0.005
DEFAULT_RFDETR_LR = 1e-4
DEFAULT_CASCADE_LR = 1e-4
DEFAULT_NUM_WORKERS = 6

# Permissive-floor COCO evaluation & validation operating-point calibration
EVAL_SCORE_FLOOR = 0.001
EVAL_FLOOR_SENSITIVITY_GRID: tuple[float, ...] = (0.001, 0.01, 0.05)
COCO_MAX_DETS: tuple[int, int, int] = (1, 10, 100)
EVAL_IOU_THRESHOLD = 0.5
CALIBRATION_THRESHOLD_GRID: tuple[float, ...] = tuple(round(0.05 + 0.01 * i, 2) for i in range(91))
DEFAULT_CONF_THRESHOLD = EVAL_SCORE_FLOOR

# Dedicated GPU latency benchmarking protocol
LATENCY_WARMUP_ITERS = 50

# Paired board-cluster bootstrap & permutation testing
BOOTSTRAP_NUM_RESAMPLES = 2000
PERMUTATION_NUM_RESAMPLES = 2000
BOOTSTRAP_ALPHA = 0.05
