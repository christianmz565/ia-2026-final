"""Export individual high-quality 600 DPI figures with figure headers from Typst templates.

Reads exact dataset counts directly from ``explore_stats.json`` (never hardcoded) and
regenerates all Tier 3 figures from ``partials/s5_analysis/aggregated.json`` and sidecars.

Usage:
    uv run python paper/figures_exported/export_figures.py [--dpi 600]
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import seaborn as sns
from PIL import Image, ImageDraw, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.constants import (  # noqa: E402
    CLASS_DISPLAY_NAMES,
    S1_OUTPUT,
    S5_OUTPUT,
    SIGNAL_ANALYSIS_FILENAME,
    UNCERTAINTY_FILENAME,
)
from src.s5_analysis.figures import (  # noqa: E402
    _fig_aug_delta_vs_baseline,
    _fig_aug_paradigm_heatmap,
    _fig_augmented_samples_grid,
    _fig_contrast_snr_vs_ap,
    _fig_paired_bootstrap_deltas,
    _fig_per_class_ap_heatmap,
    _fig_speed_accuracy_tradeoff,
    _fig_training_curves_loss,
    _fig_training_curves_map,
    _fig_training_time_comparison,
    _setup_style,
)

FIGURES_EXPORTED_DIR = PROJECT_ROOT / "paper" / "figures_exported"
DATASET_FIGURES_DIR = PROJECT_ROOT / "paper" / "figures" / "dataset"
DEFAULT_EXPLORE_STATS = S1_OUTPUT / "explore_stats.json"
DEFAULT_AGGREGATED_JSON = S5_OUTPUT / "aggregated.json"

PANEL_ORDER = [
    "Live_Knot",
    "Dead_Knot",
    "resin",
    "knot_with_crack",
    "Crack",
    "Marrow",
    "Quartzity",
    "Knot_missing",
]

FIGURE_TEMPLATES: dict[int, dict[str, str]] = {
    1: {
        "title": "Figure 1: Defect class distribution in the filtered dataset: Live Knot, Dead Knot, Resin, Crack, Knot with Crack, Marrow, Quartzite, and Missing Knot",
        "content": '#align(center)[#image("raw/figure1.png", width: 100%)]',
    },
    2: {
        "title": "Figure 2: Examples of the eight defect classes annotated in the wood dataset: Live Knot, Dead Knot, Resin, Knot with Crack, Crack, Marrow, Quartzite, and Missing Knot (left to right, top to bottom)",
        "content": """#grid(
  columns: (1fr, 1fr, 1fr, 1fr),
  gutter: 4pt,
  image("/paper/figures/dataset/Live_Knot.jpg", width: 100%),
  image("/paper/figures/dataset/Dead_Knot.jpg", width: 100%),
  image("/paper/figures/dataset/resin.jpg", width: 100%),
  image("/paper/figures/dataset/knot_with_crack.jpg", width: 100%),
  image("/paper/figures/dataset/Crack.jpg", width: 100%),
  image("/paper/figures/dataset/Marrow.jpg", width: 100%),
  image("/paper/figures/dataset/Quartzity.jpg", width: 100%),
  image("/paper/figures/dataset/Knot_missing.jpg", width: 100%),
)""",
    },
    3: {
        "title": "Figure 3: Overview of the proposed five-stage experimental pipeline for timber defect detection benchmarking",
        "content": '#align(center)[#image("/paper/figures/methods/pipeline.svg", width: 100%)]',
    },
    4: {
        "title": r"Figure 4: mAP\@0.5 performance matrix (mean ± std across 3 seeds) intersecting three detection configurations with four augmentation strategies",
        "content": '#align(center)[#image("raw/figure4.png", width: 65%)]',
    },
    5: {
        "title": r"Figure 5: mAP\@0.5:0.95 performance matrix (mean ± std across 3 seeds) for the same 12 configurations",
        "content": '#align(center)[#image("raw/figure5.png", width: 65%)]',
    },
    6: {
        "title": r"Figure 6: Impact of augmentation strategies relative to baseline ($Delta$ mAP\@0.5)",
        "content": '#align(center)[#image("raw/figure6.png", width: 100%)]',
    },
    7: {
        "title": r"Figure 7: Heatmap of average precision per defect class (AP\@0.5)",
        "content": '#align(center)[#image("raw/figure7.png", width: 100%)]',
    },
    8: {
        "title": r"Figure 8: Heatmap of average precision per defect class (AP\@0.5:0.95)",
        "content": '#align(center)[#image("raw/figure8.png", width: 100%)]',
    },
    9: {
        "title": r"Figure 9: Paired board-cluster bootstrap 95% confidence intervals for augmentation impact ($Delta$ mAP\@0.5 vs. baseline)",
        "content": '#align(center)[#image("raw/figure9.png", width: 100%)]',
    },
    10: {
        "title": r"Figure 10: Ground-truth-annotated representative instances with best AP\@0.5 per class",
        "content": '#align(center)[#image("raw/figure10.png", width: 100%)]',
    },
    11: {
        "title": r"Figure 11: Trade-off between warmed GPU inference latency (ms/image) and detection accuracy (mAP\@0.5)",
        "content": '#align(center)[#image("raw/figure11.png", width: 100%)]',
    },
    12: {
        "title": r"Figure 12: Validation convergence curves (mAP\@0.5, mean ± 1 SD across seeds)",
        "content": '#align(center)[#image("raw/figure12.png", width: 100%)]',
    },
    13: {
        "title": "Figure 13: Framework-specific training loss progression over epochs (independent y-axes; not comparable across paradigms)",
        "content": '#align(center)[#image("raw/figure13.png", width: 100%)]',
    },
    14: {
        "title": "Figure 14: Comparison of mean training time per seed across configurations",
        "content": '#align(center)[#image("raw/figure14.png", width: 100%)]',
    },
    15: {
        "title": "Figure 15: Visual comparison of training samples across augmentation arms (identical paste coordinates for BoxAug Naive vs. BoxAug PCT-Net)",
        "content": '#align(center)[#image("raw/figure15.png", width: 100%)]',
    },
    16: {
        "title": r"Figure 16: Empirical foreground–background visual contrast (CIE Lab $Delta E_{76}$) vs. per-class AP\@0.5",
        "content": '#align(center)[#image("raw/figure16.png", width: 100%)]',
    },
}


def set_png_dpi_metadata(png_path: Path, dpi: int) -> None:
    """Set physical resolution (pHYs) chunk in PNG to exact DPI using ImageMagick if available."""
    try:
        subprocess.run(
            ["magick", str(png_path), "-density", str(dpi), "-units", "PixelsPerInch", str(png_path)],
            check=True,
            capture_output=True,
        )
    except Exception as e:
        print(f"Warning: could not set ImageMagick DPI metadata on {png_path}: {e}")


def export_raw_figure1(raw_dir: Path, explore_stats_path: Path, dpi: int) -> Path:
    """Raw Figure 1: Exact defect class distribution barchart computed from ``explore_stats.json``."""
    if not explore_stats_path.exists():
        raise FileNotFoundError(f"explore_stats.json not found at {explore_stats_path}")
    stats = json.loads(explore_stats_path.read_text(encoding="utf-8"))
    class_counts: dict[str, int] = stats["class_counts"]
    total = int(stats["total_annotations"])
    if total <= 0:
        raise ValueError(f"total_annotations must be positive in {explore_stats_path}, got {total}")

    ordered = sorted(class_counts.items(), key=lambda kv: kv[1], reverse=True)
    classes = [CLASS_DISPLAY_NAMES[raw_cls] for raw_cls, _ in ordered]
    percentages = [round(100.0 * cnt / total, 1) for _, cnt in ordered]

    _setup_style()
    data = pd.DataFrame({"Class": classes, "Percentage": percentages})

    fig, ax = plt.subplots(figsize=(7, 4))
    sns.barplot(
        data=data,
        x="Percentage",
        y="Class",
        hue="Class",
        palette="muted",
        legend=False,
        ax=ax,
    )
    for container in ax.containers:
        ax.bar_label(container, fmt="%.1f%%", padding=5, fontsize=9)  # type: ignore[arg-type]

    ax.set_xlabel("Percentage (%)", fontsize=10)
    ax.set_ylabel("")
    ax.set_xlim(0, 50)
    sns.despine(left=True, bottom=True)
    plt.tight_layout()

    out_file = raw_dir / "figure1.png"
    fig.savefig(out_file, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    return out_file


def export_raw_figure10(raw_dir: Path, aggregated_path: Path, dpi: int) -> Path:
    """Raw Figure 10: Ground-truth-annotated representative instances with best AP@0.5 per class."""
    cell_width = 1200
    header_height = 92
    divider = 8
    header_bg = (0, 0, 0)
    header_fg = (255, 255, 255)

    dejavu = Path(matplotlib.__file__).resolve().parent / "mpl-data" / "fonts" / "ttf" / "DejaVuSans-Bold.ttf"

    def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        if dejavu.exists():
            return ImageFont.truetype(str(dejavu), size)
        return ImageFont.load_default()

    def _fit_font(header_text: str, max_w: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        size = 52
        while size > 16:
            font = _load_font(size)
            box = ImageDraw.Draw(Image.new("RGB", (8, 8))).textbbox((0, 0), header_text, font=font)
            if box[2] - box[0] <= max_w:
                return font
            size -= 2
        return _load_font(16)

    payload = json.loads(aggregated_path.read_text(encoding="utf-8"))
    rows = payload.get("summary_rows", payload.get("rows", []))
    best: dict[str, float] = {}
    for row in rows:
        for cls, val in (row.get("per_class_ap") or {}).items():
            if val is not None and (cls not in best or float(val) > best[cls]):
                best[cls] = float(val)

    missing = [c for c in PANEL_ORDER if c not in best]
    if missing:
        raise ValueError(f"Best AP@0.5 missing for classes: {missing}")

    easiest = max(PANEL_ORDER, key=lambda c: best[c])
    hardest = min(PANEL_ORDER, key=lambda c: best[c])

    cells: list[Image.Image] = []
    for raw in PANEL_ORDER:
        img_path = DATASET_FIGURES_DIR / f"{raw}.jpg"
        if not img_path.exists():
            raise FileNotFoundError(f"Representative image not found: {img_path}")
        img = Image.open(img_path).convert("RGB")
        scale = cell_width / img.width
        img = img.resize((cell_width, round(img.height * scale)), Image.Resampling.LANCZOS)

        header_text = f"{CLASS_DISPLAY_NAMES[raw]} \u2014 AP@0.5 {best[raw]:.2f}"
        if raw == easiest:
            header_text += " (easiest)"
        elif raw == hardest:
            header_text += " (hardest)"
        elif raw == "Knot_missing":
            header_text += " (edge-prone)"

        font = _fit_font(header_text, cell_width - 32)
        header = Image.new("RGB", (cell_width, header_height), header_bg)
        draw = ImageDraw.Draw(header)
        bbox = draw.textbbox((0, 0), header_text, font=font)
        draw.text(
            ((cell_width - (bbox[2] - bbox[0])) / 2, (header_height - (bbox[3] - bbox[1])) / 2 - bbox[1]),
            header_text,
            font=font,
            fill=header_fg,
        )
        cell = Image.new("RGB", (cell_width, header_height + img.height))
        cell.paste(header, (0, 0))
        cell.paste(img, (0, header_height))
        cells.append(cell)

    row_height = max(c.height for c in cells)
    panel = Image.new("RGB", (4 * cell_width + 3 * divider, 2 * row_height + divider), (255, 255, 255))
    for i, cell in enumerate(cells):
        row, col = divmod(i, 4)
        panel.paste(cell, (col * (cell_width + divider), row * (row_height + divider)))

    out_file = raw_dir / "figure10.png"
    panel.save(out_file, dpi=(dpi, dpi))
    return out_file


def write_typst_file(fig_num: int, output_dir: Path, max_width: str = "174mm") -> Path:
    """Write the figureX.typ file with consistent header styling matching tables_exported."""
    meta = FIGURE_TEMPLATES[fig_num]
    typ_path = output_dir / f"figure{fig_num}.typ"

    content = f"""#set page(
  width: auto,
  height: auto,
  margin: (x: 1.5cm, y: 1cm),
  fill: white
)
#set text(
  font: "Liberation Serif",
  size: 10pt
)

#box(width: {max_width})[
  #align(center)[
    #text(weight: "bold", size: 11pt)[{meta["title"]}]
  ]
  #v(6pt)

  {meta["content"]}
]
"""
    typ_path.write_text(content, encoding="utf-8")
    return typ_path


def export_all_figures(
    output_dir: Path,
    aggregated_path: Path,
    explore_stats_path: Path,
    dpi: int = 600,
    max_width: str = "174mm",
) -> list[Path]:
    """Generate and export all available manuscript figures at 600 DPI."""
    if not aggregated_path.exists():
        raise FileNotFoundError(f"Aggregated JSON not found at {aggregated_path}")

    raw_dir = output_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    _setup_style()

    aggregated_data = json.loads(aggregated_path.read_text(encoding="utf-8"))
    rows = aggregated_data.get("summary_rows", aggregated_data.get("rows", []))
    history = aggregated_data.get("history", {})

    temp_s5_dir = output_dir / ".tmp_s5"
    temp_s5_dir.mkdir(parents=True, exist_ok=True)

    active_fig_nums = [1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14]

    export_raw_figure1(raw_dir, explore_stats_path, dpi)
    _fig_aug_paradigm_heatmap(
        rows,
        "mAP_50",
        "Augmentation × Paradigm (mAP@0.5, Mean ± SD)",
        "aug_paradigm_map50_heatmap",
        "YlGnBu",
        temp_s5_dir,
        dpi,
    )
    _fig_aug_paradigm_heatmap(
        rows,
        "mAP_50_95",
        "Augmentation × Paradigm (mAP@0.5:0.95, Mean ± SD)",
        "aug_paradigm_map50_95_heatmap",
        "YlOrRd",
        temp_s5_dir,
        dpi,
    )
    shutil.copy2(temp_s5_dir / "aug_paradigm_map50_heatmap.png", raw_dir / "figure4.png")
    shutil.copy2(temp_s5_dir / "aug_paradigm_map50_95_heatmap.png", raw_dir / "figure5.png")

    _fig_aug_delta_vs_baseline(rows, temp_s5_dir, dpi)
    shutil.copy2(temp_s5_dir / "aug_delta_vs_baseline.png", raw_dir / "figure6.png")

    _fig_per_class_ap_heatmap(
        rows,
        "per_class_ap",
        "Per-Class Average Precision (AP@0.5) Heatmap",
        "per_class_ap_heatmap",
        "YlGnBu",
        temp_s5_dir,
        dpi,
    )
    shutil.copy2(temp_s5_dir / "per_class_ap_heatmap.png", raw_dir / "figure7.png")

    _fig_per_class_ap_heatmap(
        rows,
        "per_class_ap_50_95",
        "Per-Class Average Precision (AP@0.5:0.95) Heatmap",
        "per_class_ap50_95_heatmap",
        "YlOrRd",
        temp_s5_dir,
        dpi,
    )
    shutil.copy2(temp_s5_dir / "per_class_ap50_95_heatmap.png", raw_dir / "figure8.png")

    unc_path = aggregated_path.parent / UNCERTAINTY_FILENAME
    if unc_path.exists():
        _fig_paired_bootstrap_deltas(json.loads(unc_path.read_text(encoding="utf-8")), temp_s5_dir, dpi)
        shutil.copy2(temp_s5_dir / "paired_bootstrap_deltas.png", raw_dir / "figure9.png")
        active_fig_nums.append(9)

    export_raw_figure10(raw_dir, aggregated_path, dpi)

    _fig_speed_accuracy_tradeoff(rows, temp_s5_dir, dpi)
    shutil.copy2(temp_s5_dir / "speed_accuracy_tradeoff.png", raw_dir / "figure11.png")

    _fig_training_curves_map(history, temp_s5_dir, dpi)
    shutil.copy2(temp_s5_dir / "training_curves_map.png", raw_dir / "figure12.png")

    _fig_training_curves_loss(history, temp_s5_dir, dpi)
    shutil.copy2(temp_s5_dir / "training_curves_loss.png", raw_dir / "figure13.png")

    _fig_training_time_comparison(rows, temp_s5_dir, dpi)
    shutil.copy2(temp_s5_dir / "training_time_comparison.png", raw_dir / "figure14.png")

    aug_grid = _fig_augmented_samples_grid(temp_s5_dir, dpi)
    if aug_grid:
        shutil.copy2(temp_s5_dir / "augmented_samples_grid.png", raw_dir / "figure15.png")
        active_fig_nums.append(15)

    sig_path = aggregated_path.parent / SIGNAL_ANALYSIS_FILENAME
    if sig_path.exists():
        _fig_contrast_snr_vs_ap(json.loads(sig_path.read_text(encoding="utf-8")), rows, temp_s5_dir, dpi)
        shutil.copy2(temp_s5_dir / "contrast_snr_vs_ap.png", raw_dir / "figure16.png")
        active_fig_nums.append(16)

    shutil.rmtree(temp_s5_dir, ignore_errors=True)

    exported_images: list[Path] = []
    for fig_num in sorted(active_fig_nums):
        typ_path = write_typst_file(fig_num, output_dir, max_width=max_width)
        png_out = output_dir / f"figure{fig_num}.png"
        subprocess.run(
            ["typst", "compile", "--root", str(PROJECT_ROOT), "--ppi", str(dpi), str(typ_path), str(png_out)],
            check=True,
        )
        set_png_dpi_metadata(png_out, dpi)
        exported_images.append(png_out)

    print(f"Successfully exported {len(exported_images)} figures to {output_dir} at {dpi} DPI.")
    return exported_images


def main() -> None:
    parser = argparse.ArgumentParser(description="Export 600 DPI publication figures from Tier 3 results.")
    parser.add_argument("--output-dir", type=Path, default=FIGURES_EXPORTED_DIR)
    parser.add_argument("--aggregated", type=Path, default=DEFAULT_AGGREGATED_JSON)
    parser.add_argument("--explore-stats", type=Path, default=DEFAULT_EXPLORE_STATS)
    parser.add_argument("--dpi", type=int, default=600)
    parser.add_argument("--max-width", type=str, default="174mm")
    args = parser.parse_args()

    export_all_figures(
        output_dir=args.output_dir,
        aggregated_path=args.aggregated,
        explore_stats_path=args.explore_stats,
        dpi=args.dpi,
        max_width=args.max_width,
    )


if __name__ == "__main__":
    main()
