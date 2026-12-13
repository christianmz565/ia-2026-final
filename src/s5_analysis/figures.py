"""Generate publication-ready figures (Seaborn + XITS font) from multi-seed Tier 3 results.

Key revision upgrades:
- Multi-seed ``mean ± std`` annotations on performance heatmaps and shaded ±1 SD curves.
- Faceted 1x3 per-paradigm training loss plot with independent y-axes (fixes Review 1 Minor #5).
- Paired board-cluster bootstrap forest plot (Review 1 Major #2.3, Review 2 Major #4).
- Side-by-side augmented samples visual grid (Review 1 Major #4.4).
- Foreground-background contrast (Lab Delta E) vs. per-class AP scatter (Review 1 Major #5.2).

Standalone usage:
    uv run python -m src.s5_analysis.figures [--input PATH] [--figure-dpi 300]
"""

from __future__ import annotations

import json
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

import cv2
import matplotlib
import matplotlib.figure
import matplotlib.font_manager as font_manager
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import seaborn as sns
import structlog

from src.caching import config_fingerprint, run_cached_step
from src.config import AnalysisConfig
from src.constants import (
    AUGMENTED_DIR,
    CLASS_DISPLAY_NAMES,
    CLASS_NAMES,
    S5_OUTPUT,
    SIGNAL_ANALYSIS_FILENAME,
    SPLIT_DATASET,
    TRAIN_SPLIT,
    UNCERTAINTY_FILENAME,
)
from src.utils import read_yolo_labels

logger = structlog.get_logger(__name__)

MODEL_LABELS: dict[str, str] = {
    "rf_detr": "RF-DETR",
    "cascade_rcnn": "Cascade R-CNN",
    "yolo26": "YOLO26",
}

AUG_LABELS: dict[str, str] = {
    "baseline": "Baseline",
    "albumentations_balanced": "Albumentations",
    "boxaug_naive": "BoxAug Naive",
    "boxaug_pctnet": "BoxAug PCT-Net",
}


def _setup_style() -> None:
    """Set seaborn theme and attempt to load XITS serif font."""
    sns.set_theme(style="whitegrid")
    try:
        font_path = subprocess.check_output(["fc-match", "-f", "%{file}", "XITS"]).decode().strip()
        font_manager.fontManager.addfont(font_path)
        plt.rcParams["font.family"] = "XITS"
    except Exception as e:
        logger.debug("font_xits_not_loaded", error=str(e))


def _save_fig(fig: matplotlib.figure.Figure, output_dir: Path, stem: str, dpi: int = 300) -> list[Path]:
    """Save figure as both SVG and PNG."""
    output_dir.mkdir(parents=True, exist_ok=True)
    svg_out = output_dir / f"{stem}.svg"
    png_out = output_dir / f"{stem}.png"
    fig.savefig(svg_out, bbox_inches="tight")
    fig.savefig(png_out, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    return [svg_out, png_out]


def _fig_aug_paradigm_heatmap(
    rows: list[dict[str, Any]],
    metric_key: str,
    title: str,
    stem: str,
    cmap: str,
    output_dir: Path,
    dpi: int,
) -> list[Path]:
    """Model x Augmentation heatmap with ``mean ± std`` cell labels when multi-seed std exists."""
    std_key = f"{metric_key}_std"
    grid_vals: dict[str, dict[str, float]] = {}
    grid_annot: dict[str, dict[str, str]] = {}

    for r in rows:
        m = MODEL_LABELS.get(str(r.get("model", "")), str(r.get("model", "N/A")))
        a = AUG_LABELS.get(str(r.get("augmentation", "")), str(r.get("augmentation", "N/A")))
        val = float(r.get(metric_key, 0.0))
        std = r.get(std_key)
        grid_vals.setdefault(m, {})[a] = val
        if std is not None and int(r.get("num_seeds", 1)) > 1:
            grid_annot.setdefault(m, {})[a] = f"{val:.3f}\n±{float(std):.3f}"
        else:
            grid_annot.setdefault(m, {})[a] = f"{val:.3f}"

    df_val = pd.DataFrame(grid_vals).T
    df_txt = pd.DataFrame(grid_annot).T
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    if not df_val.empty:
        sns.heatmap(df_val, annot=df_txt, fmt="", cmap=cmap, cbar=True, ax=ax, linewidths=0.5)
        ax.set_ylabel("Detector Configuration", fontsize=10)
        ax.set_xlabel("Augmentation Strategy", fontsize=10)
    else:
        ax.text(0.5, 0.5, "No data available", ha="center", va="center")

    ax.set_title(title, fontsize=12)
    plt.tight_layout()
    return _save_fig(fig, output_dir, stem, dpi)


def _fig_aug_delta_vs_baseline(rows: list[dict[str, Any]], output_dir: Path, dpi: int) -> list[Path]:
    """Delta mAP@0.5 vs. baseline for each offline augmentation arm."""
    baselines = {str(r["model"]): float(r["mAP_50"]) for r in rows if r.get("augmentation") == "baseline"}
    data = []
    for r in rows:
        m = str(r.get("model", ""))
        aug = str(r.get("augmentation", ""))
        if aug != "baseline" and m in baselines:
            data.append(
                {
                    "Model": MODEL_LABELS.get(m, m),
                    "Augmentation": AUG_LABELS.get(aug, aug),
                    "Delta_mAP_50": float(r["mAP_50"]) - baselines[m],
                }
            )
    df = pd.DataFrame(data)
    fig, ax = plt.subplots(figsize=(10, 4.5))
    if not df.empty:
        sns.barplot(data=df, x="Delta_mAP_50", y="Augmentation", hue="Model", palette="coolwarm", ax=ax)
        ax.axvline(0, color="black", linestyle="--", linewidth=0.8)
        for container in ax.containers:
            ax.bar_label(container, fmt="%+.3f", padding=3, fontsize=9)  # type: ignore[arg-type]
        ax.legend(title="Model", loc="upper left", bbox_to_anchor=(1.02, 1), framealpha=0.9)
    else:
        ax.text(0.5, 0.5, "No augmentation delta data available", ha="center", va="center")

    ax.set_xlabel("Δ mAP@0.5 (vs. Baseline)", fontsize=10)
    ax.set_ylabel("")
    ax.set_title("Augmentation Impact Relative to Baseline (Δ mAP@0.5)", fontsize=12)
    sns.despine(left=True, bottom=True)
    plt.tight_layout()
    fig.subplots_adjust(right=0.85)
    return _save_fig(fig, output_dir, "aug_delta_vs_baseline", dpi)


def _fig_per_class_ap_heatmap(
    rows: list[dict[str, Any]],
    metric_key: str,
    title: str,
    stem: str,
    cmap: str,
    output_dir: Path,
    dpi: int,
) -> list[Path]:
    """Per-class AP@0.5 or AP@0.5:0.95 heatmap across all 12 configurations."""
    class_map: dict[str, dict[str, float]] = {}
    for r in rows:
        m_lbl = MODEL_LABELS.get(str(r.get("model", "")), str(r.get("model", "N/A")))
        a_lbl = AUG_LABELS.get(str(r.get("augmentation", "")), str(r.get("augmentation", "")))
        label = f"{m_lbl} ({a_lbl})" if a_lbl else m_lbl
        per_class = r.get(metric_key, {})
        if per_class:
            class_map[label] = {cls: float(val) for cls, val in per_class.items()}

    df = pd.DataFrame(class_map).T.rename(columns=CLASS_DISPLAY_NAMES)
    fig, ax = plt.subplots(figsize=(10, 5.5))
    if not df.empty:
        sns.heatmap(df, annot=True, fmt=".3f", cmap=cmap, cbar=True, ax=ax, linewidths=0.5, annot_kws={"size": 8})
        ax.set_ylabel("Model / Augmentation", fontsize=10)
        ax.set_xlabel("Defect Class", fontsize=10)
        plt.xticks(rotation=35, ha="right", fontsize=9)
        plt.yticks(fontsize=9)
    else:
        ax.text(0.5, 0.5, f"No data for {metric_key}", ha="center", va="center")

    ax.set_title(title, fontsize=12)
    plt.tight_layout()
    return _save_fig(fig, output_dir, stem, dpi)


def _aggregate_history_by_model_aug(history: dict[str, list[dict[str, Any]]]) -> pd.DataFrame:
    """Convert single-seed or multi-seed history dict into tidy DataFrame with Model, Aug, Epoch, Loss, mAP."""
    records = []
    for key, epochs in history.items():
        parts = key.split("/")
        model = parts[0]
        aug = parts[1] if len(parts) > 1 else "baseline"
        seed = parts[2] if len(parts) > 2 else "seed_42"
        for ep in epochs:
            records.append(
                {
                    "model_id": model,
                    "Model": MODEL_LABELS.get(model, model),
                    "Augmentation": AUG_LABELS.get(aug, aug),
                    "Run": f"{MODEL_LABELS.get(model, model)} ({AUG_LABELS.get(aug, aug)})",
                    "Seed": seed,
                    "Epoch": int(ep["epoch"]),
                    "val_mAP_50": float(ep["val_mAP_50"]),
                    "train_loss": float(ep["train_loss"]),
                }
            )
    return pd.DataFrame(records)


def _fig_training_curves_map(history: dict[str, list[dict[str, Any]]], output_dir: Path, dpi: int) -> list[Path]:
    """Validation mAP@0.5 convergence curves (mean ± SD shaded across seeds, faceted by paradigm)."""
    df = _aggregate_history_by_model_aug(history)
    if df.empty:
        fig, ax = plt.subplots(figsize=(10, 4.5))
        ax.text(0.5, 0.5, "No epoch history available", ha="center", va="center")
        return _save_fig(fig, output_dir, "training_curves_map", dpi)

    models = sorted(df["model_id"].unique())
    fig, axes = plt.subplots(1, len(models), figsize=(5.2 * len(models), 4.2), sharey=True)
    if len(models) == 1:
        axes = [axes]

    for ax, mid in zip(axes, models, strict=True):
        sub = df[df["model_id"] == mid]
        sns.lineplot(
            data=sub,
            x="Epoch",
            y="val_mAP_50",
            hue="Augmentation",
            style="Augmentation",
            errorbar="sd",
            markers=False,
            ax=ax,
        )
        ax.set_title(MODEL_LABELS.get(mid, mid), fontsize=11)
        ax.set_xlabel("Epoch", fontsize=10)
        ax.set_ylim(0.0, 1.0)
        ax.legend(title="Augmentation", fontsize=8, title_fontsize=8, loc="lower right")
        sns.despine(ax=ax)

    axes[0].set_ylabel("Validation mAP@0.5", fontsize=10)
    fig.suptitle("Validation Convergence Curves (mAP@0.5, Mean ± 1 SD across Seeds)", fontsize=12, y=1.02)
    plt.tight_layout()
    return _save_fig(fig, output_dir, "training_curves_map", dpi)


def _fig_training_curves_loss(history: dict[str, list[dict[str, Any]]], output_dir: Path, dpi: int) -> list[Path]:
    """1x3 faceted training loss curves with independent y-axes per detector paradigm.

    Fixes Review 1 Minor #5: losses from MMDetection, RF-DETR, and Ultralytics have
    different mathematical definitions and scales and must never share one y-axis.
    """
    df = _aggregate_history_by_model_aug(history)
    if df.empty:
        fig, ax = plt.subplots(figsize=(10, 4.5))
        ax.text(0.5, 0.5, "No epoch loss history available", ha="center", va="center")
        return _save_fig(fig, output_dir, "training_curves_loss", dpi)

    models = sorted(df["model_id"].unique())
    fig, axes = plt.subplots(1, len(models), figsize=(5.2 * len(models), 4.2), sharey=False)
    if len(models) == 1:
        axes = [axes]

    loss_labels = {
        "cascade_rcnn": "MMDetection Composite Loss",
        "rf_detr": "RF-DETR Hungarian Loss",
        "yolo26": "Ultralytics Composite Loss",
    }

    for ax, mid in zip(axes, models, strict=True):
        sub = df[df["model_id"] == mid]
        sns.lineplot(
            data=sub,
            x="Epoch",
            y="train_loss",
            hue="Augmentation",
            style="Augmentation",
            errorbar="sd",
            markers=False,
            ax=ax,
        )
        ax.set_title(MODEL_LABELS.get(mid, mid), fontsize=11)
        ax.set_xlabel("Epoch", fontsize=10)
        ax.set_ylabel(loss_labels.get(mid, "Framework Training Loss"), fontsize=9)
        ax.legend(title="Augmentation", fontsize=8, title_fontsize=8, loc="upper right")
        sns.despine(ax=ax)

    fig.suptitle(
        "Framework-Specific Training Loss Progression (Independent Y-Axes; Not Comparable Across Paradigms)",
        fontsize=11,
        y=1.02,
    )
    plt.tight_layout()
    return _save_fig(fig, output_dir, "training_curves_loss", dpi)


def _fig_speed_accuracy_tradeoff(rows: list[dict[str, Any]], output_dir: Path, dpi: int) -> list[Path]:
    """Scatter plot of mAP@0.5 vs. dedicated warmed GPU forward latency (batch=1)."""
    from adjustText import adjust_text

    fig, ax = plt.subplots(figsize=(9, 5))
    model_groups: dict[str, list[tuple[float, float, float, str]]] = defaultdict(list)

    for r in rows:
        if "benchmark_forward_ms" not in r:
            continue
        m_lbl = MODEL_LABELS.get(str(r["model"]), str(r["model"]))
        a_lbl = AUG_LABELS.get(str(r["augmentation"]), str(r["augmentation"]))
        x = float(r["benchmark_forward_ms"])
        y = float(r.get("mAP_50", 0.0))
        y_err = float(r.get("mAP_50_std", 0.0) or 0.0)
        if x > 0.0:
            model_groups[m_lbl].append((x, y, y_err, f"{m_lbl} ({a_lbl})"))

    if not model_groups:
        ax.text(0.5, 0.5, "No timing/accuracy data available", ha="center", va="center")
    else:
        all_y = [y for pts in model_groups.values() for _, y, _, _ in pts]
        y_pad = max((max(all_y) - min(all_y)) * 0.2, 0.03)
        colors = sns.color_palette("muted", n_colors=len(model_groups))
        texts = []
        for idx, (model_key, points) in enumerate(sorted(model_groups.items())):
            xs = [p[0] for p in points]
            ys = [p[1] for p in points]
            yerrs = [p[2] for p in points]
            ax.errorbar(
                xs,
                ys,
                yerr=yerrs if any(yerrs) else None,
                fmt="o",
                markersize=8,
                capsize=3,
                label=model_key,
                color=colors[idx],
                zorder=5,
            )
            for x, y, _, lbl in points:
                texts.append(ax.text(x, y, lbl, fontsize=8))
        adjust_text(texts, ax=ax, arrowprops={"arrowstyle": "-", "color": "gray", "lw": 0.5})
        ax.set_ylim(max(0.0, min(all_y) - y_pad), min(1.0, max(all_y) + y_pad))

    ax.set_xlabel("Warmed GPU Inference Latency per Image (ms, Batch=1)", fontsize=10)
    ax.set_ylabel("mAP@0.5 (Mean ± SD)", fontsize=10)
    ax.set_title("Speed vs. Detection Accuracy Trade-off", fontsize=12)
    ax.legend(title="Model", fontsize=9, title_fontsize=10, loc="lower right")
    sns.despine()
    plt.tight_layout()
    return _save_fig(fig, output_dir, "speed_accuracy_tradeoff", dpi)


def _fig_training_time_comparison(rows: list[dict[str, Any]], output_dir: Path, dpi: int) -> list[Path]:
    """Total training duration in hours (mean per seed) across model x augmentation combos."""
    data = []
    for r in rows:
        m_lbl = MODEL_LABELS.get(str(r.get("model", "")), str(r.get("model", "N/A")))
        a_lbl = AUG_LABELS.get(str(r.get("augmentation", "")), str(r.get("augmentation", "")))
        data.append({"Combo": f"{m_lbl} ({a_lbl})", "Hours": float(r.get("train_total_hours", 0.0))})

    df = pd.DataFrame(data)
    fig, ax = plt.subplots(figsize=(8.5, 4.5))
    if not df.empty and df["Hours"].sum() > 0:
        sns.barplot(data=df, x="Hours", y="Combo", hue="Combo", palette="crest", legend=False, ax=ax)
        for container in ax.containers:
            ax.bar_label(container, fmt="%.2fh", padding=3, fontsize=9)  # type: ignore[arg-type]
    else:
        ax.text(0.5, 0.5, "No training time data available", ha="center", va="center")

    ax.set_xlabel("Mean Training Time per Seed (Hours)", fontsize=10)
    ax.set_ylabel("")
    ax.set_title("Training Time Comparison Across Configurations", fontsize=12)
    sns.despine(left=True, bottom=True)
    plt.tight_layout()
    return _save_fig(fig, output_dir, "training_time_comparison", dpi)


def _fig_paired_bootstrap_deltas(uncertainty: dict[str, Any], output_dir: Path, dpi: int) -> list[Path]:
    """Forest plot of paired board-cluster bootstrap 95% CIs for Delta mAP@0.5 vs. Baseline."""
    comps = uncertainty.get("augmentation_vs_baseline", [])
    fig, ax = plt.subplots(figsize=(9, max(4.0, 0.55 * len(comps) + 1.5)))
    if not comps:
        ax.text(0.5, 0.5, "No paired bootstrap comparisons available", ha="center", va="center")
        return _save_fig(fig, output_dir, "paired_bootstrap_deltas", dpi)

    labels = []
    deltas = []
    lo_errs = []
    hi_errs = []
    p_holm_vals = []
    for c in comps:
        m_lbl = MODEL_LABELS.get(c["model"], c["model"])
        a_lbl = AUG_LABELS.get(c["arm_a"], c["arm_a"])
        stat = c["board_cluster"]["delta_mAP_50"]
        labels.append(f"{m_lbl}: {a_lbl} − Baseline")
        d = float(stat["delta"])
        deltas.append(d)
        lo_errs.append(max(0.0, d - float(stat["ci_lo"])))
        hi_errs.append(max(0.0, float(stat["ci_hi"]) - d))
        p_holm_vals.append(float(stat.get("p_value_holm", stat["p_value"])))

    y_pos = np.arange(len(labels))
    ax.axvline(0.0, color="black", linestyle="--", linewidth=1.0)
    ax.errorbar(
        deltas,
        y_pos,
        xerr=[lo_errs, hi_errs],
        fmt="o",
        color="#2b5c8f",
        ecolor="#2b5c8f",
        elinewidth=1.6,
        capsize=4,
        markersize=6,
    )
    for y, d, hi_e, ph in zip(y_pos, deltas, hi_errs, p_holm_vals, strict=True):
        ax.text(d + hi_e + 0.004, y, f"{d:+.3f} (p_Holm={ph:.3f})", va="center", fontsize=8)

    ax.set_yticks(y_pos)
    ax.set_yticklabels(labels, fontsize=9)
    ax.invert_yaxis()
    ax.set_xlabel("Paired Board-Cluster Bootstrap Δ mAP@0.5 (95% CI)", fontsize=10)
    ax.set_title("Paired Augmentation Effects vs. Baseline (Board-Cluster Bootstrap)", fontsize=12)
    sns.despine()
    plt.tight_layout()
    return _save_fig(fig, output_dir, "paired_bootstrap_deltas", dpi)


def _fig_contrast_snr_vs_ap(
    signal_report: dict[str, Any],
    rows: list[dict[str, Any]],
    output_dir: Path,
    dpi: int,
) -> list[Path]:
    """Scatter plot linking empirical CIE Lab Delta E contrast and median box area to per-class AP@0.5."""
    per_cls = signal_report.get("per_class", {})
    fig, ax = plt.subplots(figsize=(8.2, 5.0))
    pts = []
    for cname in CLASS_NAMES:
        info = per_cls.get(cname, {})
        if info.get("count", 0) <= 0:
            continue
        ap_vals = [float(r["per_class_ap"][cname]) for r in rows if cname in (r.get("per_class_ap") or {})]
        if not ap_vals:
            continue
        pts.append(
            {
                "Class": CLASS_DISPLAY_NAMES[cname],
                "DeltaE": float(info["delta_e76_median"]),
                "AP50": float(np.mean(ap_vals)),
                "Count": int(info["count"]),
            }
        )

    if not pts:
        ax.text(0.5, 0.5, "No signal/AP data available", ha="center", va="center")
        return _save_fig(fig, output_dir, "contrast_snr_vs_ap", dpi)

    df = pd.DataFrame(pts)
    sizes = 80 + 420 * (df["Count"] / df["Count"].max())
    ax.scatter(df["DeltaE"], df["AP50"], s=sizes, alpha=0.8, color="#3b7a9e", edgecolors="black", linewidth=0.7)
    for _, row in df.iterrows():
        ax.annotate(
            f"{row['Class']} (n={int(row['Count'])})",
            (row["DeltaE"], row["AP50"]),
            xytext=(6, 4),
            textcoords="offset points",
            fontsize=8.5,
        )

    corr = signal_report.get("spearman_correlations", {}).get("ap50_vs_delta_e76")
    subtitle = f" (Spearman ρ={corr['rho']:.2f}, p={corr['p_value']:.3f})" if corr else ""
    ax.set_xlabel("Median Foreground–Background Color Contrast (CIE Lab ΔE₇₆)", fontsize=10)
    ax.set_ylabel("Mean Per-Class AP@0.5 Across Benchmark Configurations", fontsize=10)
    ax.set_title(f"Visual Contrast vs. Per-Class Detection AP{subtitle}", fontsize=11.5)
    ax.set_ylim(0.0, 1.05)
    sns.despine()
    plt.tight_layout()
    return _save_fig(fig, output_dir, "contrast_snr_vs_ap", dpi)


def _fig_augmented_samples_grid(output_dir: Path, dpi: int) -> list[Path]:
    """Visual grid showing real baseline vs. Albumentations vs. BoxAug Naive vs. BoxAug PCT-Net."""
    arms = [
        ("Baseline (Real)", SPLIT_DATASET / TRAIN_SPLIT),
        ("Albumentations Balanced", AUGMENTED_DIR / "albumentations_balanced" / TRAIN_SPLIT),
        ("BoxAug Naive (Direct Paste)", AUGMENTED_DIR / "boxaug_naive" / TRAIN_SPLIT),
        ("BoxAug PCT-Net (Harmonized)", AUGMENTED_DIR / "boxaug_pctnet" / TRAIN_SPLIT),
    ]
    if not all((d / "images").exists() for _, d in arms):
        logger.info("skipping_augmented_samples_grid_missing_dirs")
        return []

    # Pick a modified image shared between boxaug_naive and boxaug_pctnet for direct visual comparison
    naive_stats_path = AUGMENTED_DIR / "boxaug_naive" / "augmentation_stats.json"
    sample_names: list[str] = []
    if naive_stats_path.exists():
        sample_names = json.loads(naive_stats_path.read_text(encoding="utf-8")).get("sample_modified_images", [])[:2]
    if not sample_names:
        sample_names = sorted(p.name for p in (SPLIT_DATASET / TRAIN_SPLIT / "images").glob("*.jpg"))[:2]

    alb_aug_imgs = sorted((AUGMENTED_DIR / "albumentations_balanced" / TRAIN_SPLIT / "images").glob("*_augbal_*.jpg"))

    n_rows = min(2, len(sample_names))
    fig, axes = plt.subplots(n_rows, len(arms), figsize=(16, 3.3 * n_rows))
    if n_rows == 1:
        axes = np.asarray([axes])

    for r_idx in range(n_rows):
        base_name = sample_names[r_idx]
        for c_idx, (title, arm_dir) in enumerate(arms):
            ax = axes[r_idx, c_idx]
            if c_idx == 1 and r_idx < len(alb_aug_imgs):
                img_path = alb_aug_imgs[r_idx]
            else:
                img_path = arm_dir / "images" / base_name
            lbl_path = arm_dir / "labels" / f"{img_path.stem}.txt"
            img_bgr = cv2.imread(str(img_path))
            if img_bgr is None:
                ax.axis("off")
                continue
            img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
            h, w = img_rgb.shape[:2]
            if lbl_path.exists():
                for box in read_yolo_labels(lbl_path):
                    x1, y1, x2, y2 = box.to_xyxy(w, h)
                    cv2.rectangle(img_rgb, (x1, y1), (x2, y2), (220, 40, 40), 2)
                    cv2.putText(
                        img_rgb,
                        CLASS_DISPLAY_NAMES[CLASS_NAMES[box.class_id]],
                        (x1, max(16, y1 - 4)),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.45,
                        (220, 40, 40),
                        1,
                        cv2.LINE_AA,
                    )
            ax.imshow(img_rgb)
            if r_idx == 0:
                ax.set_title(title, fontsize=10.5, fontweight="bold")
            ax.axis("off")

    fig.suptitle(
        "Representative Training Samples Across Augmentation Arms (Identical Coordinates for BoxAug Naive vs. PCT-Net)",
        fontsize=12,
    )
    plt.tight_layout()
    return _save_fig(fig, output_dir, "augmented_samples_grid", dpi)


def generate_figures(
    aggregated: dict[str, Any],
    output_dir: Path | str | None = None,
    config: AnalysisConfig | None = None,
    uncertainty: dict[str, Any] | None = None,
    signal_report: dict[str, Any] | None = None,
    force: bool = False,
) -> list[Path]:
    """Generate all publication figures from multi-seed aggregated results and sidecars."""
    config = config or AnalysisConfig()
    matplotlib.use(config.figure_backend or "Agg")
    _setup_style()

    resolved_output_dir = Path(output_dir or (S5_OUTPUT / "figures"))

    def _do_generate() -> list[Path]:
        resolved_output_dir.mkdir(parents=True, exist_ok=True)
        rows = aggregated.get("summary_rows", aggregated.get("rows", []))
        history = aggregated.get("history", {})

        unc_data = uncertainty
        if unc_data is None:
            unc_path = resolved_output_dir.parent / UNCERTAINTY_FILENAME
            if unc_path.exists():
                unc_data = json.loads(unc_path.read_text(encoding="utf-8"))

        sig_data = signal_report
        if sig_data is None:
            sig_path = resolved_output_dir.parent / SIGNAL_ANALYSIS_FILENAME
            if sig_path.exists():
                sig_data = json.loads(sig_path.read_text(encoding="utf-8"))

        all_paths: list[Path] = []
        all_paths.extend(
            _fig_aug_paradigm_heatmap(
                rows,
                "mAP_50",
                "Augmentation × Paradigm (mAP@0.5, Mean ± SD)",
                "aug_paradigm_map50_heatmap",
                "YlGnBu",
                resolved_output_dir,
                config.figure_dpi,
            )
        )
        all_paths.extend(
            _fig_aug_paradigm_heatmap(
                rows,
                "mAP_50_95",
                "Augmentation × Paradigm (mAP@0.5:0.95, Mean ± SD)",
                "aug_paradigm_map50_95_heatmap",
                "YlOrRd",
                resolved_output_dir,
                config.figure_dpi,
            )
        )
        all_paths.extend(_fig_aug_delta_vs_baseline(rows, resolved_output_dir, config.figure_dpi))
        all_paths.extend(
            _fig_per_class_ap_heatmap(
                rows,
                "per_class_ap",
                "Per-Class Average Precision (AP@0.5) Heatmap",
                "per_class_ap_heatmap",
                "YlGnBu",
                resolved_output_dir,
                config.figure_dpi,
            )
        )
        all_paths.extend(
            _fig_per_class_ap_heatmap(
                rows,
                "per_class_ap_50_95",
                "Per-Class Average Precision (AP@0.5:0.95) Heatmap",
                "per_class_ap50_95_heatmap",
                "YlOrRd",
                resolved_output_dir,
                config.figure_dpi,
            )
        )
        all_paths.extend(_fig_training_curves_map(history, resolved_output_dir, config.figure_dpi))
        all_paths.extend(_fig_training_curves_loss(history, resolved_output_dir, config.figure_dpi))
        all_paths.extend(_fig_training_time_comparison(rows, resolved_output_dir, config.figure_dpi))
        all_paths.extend(_fig_speed_accuracy_tradeoff(rows, resolved_output_dir, config.figure_dpi))
        all_paths.extend(_fig_augmented_samples_grid(resolved_output_dir, config.figure_dpi))

        if unc_data:
            all_paths.extend(_fig_paired_bootstrap_deltas(unc_data, resolved_output_dir, config.figure_dpi))
        if sig_data:
            all_paths.extend(_fig_contrast_snr_vs_ap(sig_data, rows, resolved_output_dir, config.figure_dpi))

        marker = resolved_output_dir / ".figures_generated"
        marker.touch()
        all_paths.append(marker)
        logger.info("generate_figures_complete", count=len(all_paths))
        return all_paths

    res = run_cached_step(
        step_name="generate_figures",
        target_path=resolved_output_dir / ".figures_generated",
        fn=_do_generate,
        force=force,
        loader=lambda p: list(p.parent.glob("*")),
        fingerprint=config_fingerprint({"output_dir": str(resolved_output_dir), "config": config}),
    )
    return res if isinstance(res, list) else list(resolved_output_dir.glob("*"))


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=AnalysisConfig,
        run_fn=lambda cfg: generate_figures(
            json.loads(Path(cfg.input).read_text(encoding="utf-8")) if cfg.input else {},
            output_dir=Path(cfg.output_dir) if cfg.output_dir else None,
            config=cfg,
            force=True,
        ),
        description="Generate comparison figures",
        required_fields=["input"],
    )
