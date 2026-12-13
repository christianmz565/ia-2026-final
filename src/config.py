"""Typed configuration models for the entire pipeline.

Every section gets its own Pydantic model. The global ``PipelineConfig`` nests
all section configs so that the CLI can override any leaf value via flags like
``--s3_train seeds=42,43,44 yolo26.epochs=100``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from src.constants import (
    DEFAULT_AUGMENTS,
    DEFAULT_CASCADE_EPOCHS,
    DEFAULT_CASCADE_LR,
    DEFAULT_CASCADE_PATIENCE,
    DEFAULT_MAJORITY_DOWNSAMPLE_RATIO,
    DEFAULT_MODELS,
    DEFAULT_NUM_WORKERS,
    DEFAULT_OFFLINE_AUGMENTS,
    DEFAULT_PATIENCE,
    DEFAULT_RFDETR_EPOCHS,
    DEFAULT_RFDETR_LR,
    DEFAULT_SEED,
    DEFAULT_SEEDS,
    DEFAULT_SPLIT_RATIOS,
    DEFAULT_YOLO_EPOCHS,
    DEFAULT_YOLO_PATIENCE,
    EVAL_SCORE_FLOOR,
    KAGGLE_DATASET,
    MIN_ABSOLUTE_DIM_PX,
    MIN_ELONGATED_DIM_PX,
    MIN_LABEL_AREA_PX,
    TARGET_IMG_HEIGHT,
    TARGET_IMG_WIDTH,
)
from src.s2_augments.augmentations import (
    AlbumentationsBalancedConfig,
    BoxAugNaiveConfig,
    BoxAugPctNetConfig,
)
from src.utils import get_default_device

_default_device = get_default_device


class DownloadConfig(BaseModel):
    """Configuration for dataset download."""

    kaggle_dataset: str = Field(default=KAGGLE_DATASET, description="Kaggle dataset slug")
    force_redownload: bool = Field(default=False, description="Re-download even if exists")


class PreprocessConfig(BaseModel):
    """Configuration for image downscaling, cropping, and label filtering."""

    scale_factor: float = Field(default=0.5, description="Factor to resize image (e.g. 0.5 for 50%)")
    min_absolute_dim_px: float = Field(
        default=MIN_ABSOLUTE_DIM_PX, description="Minimum absolute width and height in pixels after downscale"
    )
    min_label_area_px: float = Field(
        default=MIN_LABEL_AREA_PX, description="Minimum bounding box area in pixels after downscale"
    )
    min_elongated_dim_px: float = Field(
        default=MIN_ELONGATED_DIM_PX, description="Minimum major dimension for elongated labels"
    )


class SplitConfig(BaseModel):
    """Configuration for board-grouped train/valid/test splitting."""

    ratios: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_SPLIT_RATIOS))
    seed: int = Field(default=DEFAULT_SEED, description="Random seed for deterministic tie-breaking")
    group_by_board: bool = Field(default=True, description="Group frames strictly by physical board prefix")
    majority_downsample_ratio: float = Field(
        default=DEFAULT_MAJORITY_DOWNSAMPLE_RATIO,
        description="Fraction of pure majority planks (classes 1 and 4) to drop from train split",
    )
    manifest_export_path: str = Field(
        default="",
        description="Optional override path for tracked CSV split manifest (defaults to manifests/split_manifest.csv)",
    )


class S1Config(BaseModel):
    """Configuration for the s1_prepare section."""

    download: DownloadConfig = Field(default_factory=DownloadConfig)
    preprocess: PreprocessConfig = Field(default_factory=PreprocessConfig)
    split: SplitConfig = Field(default_factory=SplitConfig)


class AugmentConfig(BaseModel):
    """Top-level offline augmentation configuration."""

    methods: list[str] = Field(
        default_factory=lambda: list(DEFAULT_OFFLINE_AUGMENTS),
        description="List of offline augmentation method names to apply",
    )
    device: str = Field(
        default_factory=get_default_device,
        description="Target device for GPU-accelerated augmentations (e.g. 'cuda:0' or 'cpu')",
    )
    albumentations_balanced: AlbumentationsBalancedConfig = Field(default_factory=AlbumentationsBalancedConfig)
    boxaug_naive: BoxAugNaiveConfig = Field(default_factory=BoxAugNaiveConfig)
    boxaug_pctnet: BoxAugPctNetConfig = Field(default_factory=BoxAugPctNetConfig)


class S2Config(BaseModel):
    """Configuration for the s2_augments section."""

    augment: AugmentConfig = Field(default_factory=AugmentConfig)


class YOLO26Config(BaseModel):
    """YOLO26 training hyper-parameters."""

    model_config = {"protected_namespaces": ()}

    data_dir: str = Field(default="", description="Path to training data directory")
    output_dir: str = Field(default="", description="Path to output directory")
    model_size: str = Field(default="yolo26m.pt", description="YOLO26 variant")
    epochs: int = Field(default=DEFAULT_YOLO_EPOCHS)
    target_width: int = Field(default=TARGET_IMG_WIDTH, description="Target width for rectangular training")
    target_height: int = Field(default=TARGET_IMG_HEIGHT, description="Target height for rectangular training")
    rect: bool = Field(default=True, description="Enable rectangular training preserving aspect ratio")
    batch: int = Field(default=16)
    lr0: float = Field(default=0.01)
    patience: int = Field(default=DEFAULT_YOLO_PATIENCE, description="Early stopping patience")
    device: str = Field(default_factory=_default_device)
    seed: int = Field(default=DEFAULT_SEED, description="Training random seed")
    num_workers: int = Field(default=DEFAULT_NUM_WORKERS, description="Dataloader worker count")
    cache: str | bool = Field(default="ram", description="Ultralytics dataset caching mode ('ram', 'disk', or False)")
    freeze_layer_count: int | None = Field(
        default=None, description="Number of initial backbone layers to freeze during training"
    )


class CascadeRCNNConfig(BaseModel):
    """Cascade R-CNN training hyper-parameters (MMDetection)."""

    data_dir: str = Field(default="", description="Path to training data directory")
    output_dir: str = Field(default="", description="Path to output directory")
    config_file: str = Field(default="cascade_rcnn_r50_fpn_1x_coco.py")
    epochs: int = Field(default=DEFAULT_CASCADE_EPOCHS)
    target_width: int = Field(default=TARGET_IMG_WIDTH, description="Target scale width")
    target_height: int = Field(default=TARGET_IMG_HEIGHT, description="Target scale height")
    batch_size: int = Field(default=8)
    lr: float = Field(default=DEFAULT_CASCADE_LR)
    patience: int = Field(default=DEFAULT_CASCADE_PATIENCE, description="Early stopping patience")
    device: str = Field(default_factory=_default_device)
    seed: int = Field(default=DEFAULT_SEED, description="Training random seed")
    num_workers: int = Field(default=DEFAULT_NUM_WORKERS, description="Dataloader worker count")


class RFDETRConfig(BaseModel):
    """RF-DETR training hyper-parameters."""

    model_config = {"protected_namespaces": ()}

    data_dir: str = Field(default="", description="Path to training data directory")
    output_dir: str = Field(default="", description="Path to output directory")
    model_size: str = Field(default="rfdetr-m.pt", description="RF-DETR variant")
    epochs: int = Field(default=DEFAULT_RFDETR_EPOCHS)
    imgsz: int = Field(default=512)
    batch: int = Field(default=8)
    lr0: float = Field(default=DEFAULT_RFDETR_LR)
    patience: int = Field(default=DEFAULT_PATIENCE, description="Early stopping patience")
    square_resize: bool = Field(default=False, description="Whether to force square resize or preserve aspect ratio")
    gradient_checkpointing: bool = Field(
        default=False,
        description="Disable on >=16GB GPUs for ~30% faster backward pass without changing math",
    )
    device: str = Field(default_factory=_default_device)
    seed: int = Field(default=DEFAULT_SEED, description="Training random seed")
    num_workers: int = Field(default=DEFAULT_NUM_WORKERS, description="Dataloader worker count")


class S3Config(BaseModel):
    """Configuration for the s3_train section."""

    models: list[str] = Field(
        default_factory=lambda: list(DEFAULT_MODELS),
        description="Model paradigms to train",
    )
    augments: list[str] = Field(
        default_factory=lambda: list(DEFAULT_AUGMENTS),
        description="Augmentation dataset splits to train models on",
    )
    seeds: list[int] = Field(
        default_factory=lambda: list(DEFAULT_SEEDS),
        description="Paired random seeds for multi-run evaluation",
    )
    match_optimizer_steps: bool = Field(
        default=True,
        description="Scale epochs on larger augmented arms (e.g. albumentations_balanced) to match baseline realized optimizer steps",
    )
    rf_detr: RFDETRConfig = Field(default_factory=RFDETRConfig)
    cascade_rcnn: CascadeRCNNConfig = Field(default_factory=CascadeRCNNConfig)
    yolo26: YOLO26Config = Field(default_factory=YOLO26Config)


class EvalConfig(BaseModel):
    """Evaluation parameters."""

    model_config = {"protected_namespaces": ()}

    model_path: str = Field(default="", description="Path to trained model")
    data_dir: str = Field(default="", description="Path to test data directory")
    predictions: str = Field(default="", description="Path to predictions file")
    ground_truth: str = Field(default="", description="Path to ground truth annotations")
    output_path: str = Field(default="", description="Path to output results file")
    checkpoint: str = Field(
        default="", description="Explicit checkpoint file; empty resolves by priority and fails on ambiguity"
    )
    device: str = Field(default_factory=_default_device)
    conf_threshold: float = Field(
        default=EVAL_SCORE_FLOOR,
        description="Permissive score floor for COCO AP evaluation (default 0.001 across all models)",
    )
    calibration_mode: Literal["per_arm", "per_family_baseline"] = Field(
        default="per_arm",
        description="Primary operating-point threshold policy (both are computed and reported)",
    )
    max_images: int | None = Field(default=None, description="Max test images for seeded sampled inference")
    sample_seed: int = Field(default=DEFAULT_SEED, description="Seed for max_images sampling")
    resolution: int | None = Field(
        default=None, description="Input resolution for RF-DETR eval (defaults to RFDETRConfig.imgsz)"
    )
    run_latency_benchmark: bool = Field(default=True, description="Run dedicated warmed GPU latency benchmark")
    run_complexity_profile: bool = Field(default=True, description="Profile exact Params (M) and GFLOPs at 960x384")


class S4Config(BaseModel):
    """Configuration for the s4_evaluate section."""

    models: list[str] = Field(
        default_factory=lambda: list(DEFAULT_MODELS),
        description="Model paradigms to evaluate",
    )
    augments: list[str] = Field(
        default_factory=lambda: list(DEFAULT_AUGMENTS),
        description="Augmentation dataset splits to evaluate",
    )
    seeds: list[int] = Field(
        default_factory=lambda: list(DEFAULT_SEEDS),
        description="Paired random seeds to evaluate",
    )
    eval: EvalConfig = Field(default_factory=EvalConfig)


class AnalysisConfig(BaseModel):
    """Analysis and output preferences."""

    input: str = Field(default="", description="Path to aggregated results JSON")
    output_dir: str = Field(default="", description="Path to output directory")
    output_format: str = Field(default="latex", description="Table format: latex, markdown, csv")
    figure_dpi: int = Field(default=300)
    figure_backend: str = Field(default="Agg")
    run_uncertainty: bool = Field(default=True, description="Run paired board-cluster bootstrap and permutation tests")
    run_signal_analysis: bool = Field(default=True, description="Run foreground-vs-background contrast/SNR analysis")


class S5Config(BaseModel):
    """Configuration for the s5_analysis section."""

    results_dir: str = Field(default="", description="Path to results directory")
    analysis: AnalysisConfig = Field(default_factory=AnalysisConfig)


class PipelineConfig(BaseModel):
    """Root configuration that nests every section."""

    s1_prepare: S1Config = Field(default_factory=S1Config)
    s2_augments: S2Config = Field(default_factory=S2Config)
    s3_train: S3Config = Field(default_factory=S3Config)
    s4_evaluate: S4Config = Field(default_factory=S4Config)
    s5_analysis: S5Config = Field(default_factory=S5Config)
    log_level: str = Field(default="INFO", description="Log level for structlog")
