"""Aggregate multi-seed evaluation results from s4_evaluate and join with s3_train provenance.

Produces both per-seed records (``per_seed_rows``) and grouped multi-seed ``mean ± std``
summaries (``summary_rows`` and ``rows`` for downstream plotting), plus latency and
model complexity summaries when present.

Standalone usage:
    uv run python -m src.s5_analysis.aggregate [--results-dir PATH]
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import structlog

from src.caching import config_fingerprint, run_cached_step
from src.constants import (
    CLASS_NAMES,
    COMPLEXITY_FILENAME,
    LATENCY_FILENAME,
    S3_OUTPUT,
    S4_OUTPUT,
    S5_OUTPUT,
)

logger = structlog.get_logger(__name__)

SUMMARY_SCALAR_KEYS: tuple[str, ...] = (
    "mAP_50",
    "mAP_50_95",
    "mAP_75",
    "ap_small",
    "ap_medium",
    "ap_large",
    "ar_100",
    "precision",
    "recall",
    "f1",
    "operating_threshold",
    "val_calibrated_threshold",
    "val_calibrated_f1",
    "avg_inference_ms",
    "train_total_hours",
    "train_epochs_completed",
    "train_best_epoch",
    "train_realized_optimizer_steps",
    "clean_false_alarm_rate",
    "clean_mean_fp_per_image",
)


def _mean_std(values: list[float]) -> tuple[float | None, float | None]:
    """Compute sample mean and std (ddof=1 when n > 1, else 0.0)."""
    if not values:
        return None, None
    arr = np.asarray(values, dtype=float)
    mean_v = float(np.mean(arr))
    std_v = float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0
    return round(mean_v, 4), round(std_v, 4)


def _load_training_meta(model: str, aug: str, seed: int | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load summary_report.json and history.json from s3_train for one (model, aug, seed) run."""
    base = (S3_OUTPUT / model / aug / f"seed_{seed}") if seed is not None else (S3_OUTPUT / model / aug)
    meta: dict[str, Any] = {}

    sr_path = base / "summary_report.json"
    if sr_path.exists():
        sr = json.loads(sr_path.read_text(encoding="utf-8"))
        for key, sr_key, conv in (
            ("train_total_seconds", "total_elapsed_seconds", float),
            ("train_total_hours", "total_elapsed_hours", float),
            ("train_epochs_completed", "epochs_completed", int),
            ("train_avg_epoch_sec", "average_epoch_time_seconds", float),
            ("train_image_count", "train_image_count", int),
            ("train_batch_size", "batch_size", int),
            ("train_steps_per_epoch", "steps_per_epoch", int),
            ("train_realized_optimizer_steps", "realized_optimizer_steps", int),
        ):
            if sr_key in sr and sr[sr_key] is not None:
                meta[key] = conv(sr[sr_key])
        for str_key in ("checkpoint_selection_rule", "framework_online_augmentations"):
            if str_key in sr:
                meta[str_key] = sr[str_key]

    hist_path = base / "history.json"
    history: list[dict[str, Any]] = []
    if hist_path.exists():
        history = json.loads(hist_path.read_text(encoding="utf-8"))
        if history:
            best = max(history, key=lambda e: e["val_mAP_50_95"])
            meta["train_best_epoch"] = int(best["epoch"])
            meta["train_best_val_mAP_50"] = float(best["val_mAP_50"])
            meta["train_best_val_mAP_50_95"] = float(best["val_mAP_50_95"])
            if "val_per_class_mAP" in best:
                meta["train_best_val_per_class_mAP"] = best["val_per_class_mAP"]

    return meta, history


def _summarize_group(model: str, aug: str, group_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute multi-seed mean ± std summary row for one (model, aug) pair."""
    summary: dict[str, Any] = {
        "model": model,
        "augmentation": aug,
        "num_seeds": len(group_rows),
        "seeds": sorted(int(r["seed"]) for r in group_rows if r.get("seed") is not None),
    }
    for key in SUMMARY_SCALAR_KEYS:
        vals = [float(r[key]) for r in group_rows if r.get(key) is not None]
        mean_v, std_v = _mean_std(vals)
        if mean_v is not None:
            summary[key] = mean_v
            summary[f"{key}_std"] = std_v

    for dict_key in ("per_class_ap", "per_class_ap_50_95"):
        mean_map: dict[str, float] = {}
        std_map: dict[str, float] = {}
        for cname in CLASS_NAMES:
            vals = [float(r[dict_key][cname]) for r in group_rows if dict_key in r and cname in r[dict_key]]
            m_v, s_v = _mean_std(vals)
            if m_v is not None and s_v is not None:
                mean_map[cname] = m_v
                std_map[cname] = s_v
        if mean_map:
            summary[dict_key] = mean_map
            summary[f"{dict_key}_std"] = std_map

    # Aggregate floor sensitivity across seeds
    floor_keys = sorted({k for r in group_rows for k in (r.get("floor_sensitivity") or {})})
    if floor_keys:
        fs_summary: dict[str, dict[str, float | None]] = {}
        for fk in floor_keys:
            m50_vals = [
                float(r["floor_sensitivity"][fk]["mAP_50"])
                for r in group_rows
                if fk in (r.get("floor_sensitivity") or {})
            ]
            m5095_vals = [
                float(r["floor_sensitivity"][fk]["mAP_50_95"])
                for r in group_rows
                if fk in (r.get("floor_sensitivity") or {})
            ]
            m50_m, m50_s = _mean_std(m50_vals)
            m95_m, m95_s = _mean_std(m5095_vals)
            fs_summary[fk] = {
                "mAP_50_mean": m50_m,
                "mAP_50_std": m50_s,
                "mAP_50_95_mean": m95_m,
                "mAP_50_95_std": m95_s,
            }
        summary["floor_sensitivity"] = fs_summary

    return summary


def aggregate_results(
    results_dir: Path | str | None = None,
    output_path: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Load all result JSONs from s4_evaluate, join training metadata, and aggregate across seeds."""
    resolved_input = Path(results_dir or S4_OUTPUT)
    resolved_output = Path(output_path or (S5_OUTPUT / "aggregated.json"))

    def _aggregate() -> dict[str, Any]:
        result_files = sorted(resolved_input.rglob("results.json"))
        if not result_files:
            raise FileNotFoundError(f"No results.json files found under {resolved_input}")
        logger.info("aggregating_results", count=len(result_files), directory=str(resolved_input))

        per_seed_rows: list[dict[str, Any]] = []
        history: dict[str, list[dict[str, Any]]] = {}
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

        for rf in result_files:
            data = json.loads(rf.read_text(encoding="utf-8"))
            data["_source_file"] = str(rf.relative_to(resolved_input))

            if "model" not in data or "augmentation" not in data:
                raise ValueError(f"Result file missing 'model' or 'augmentation' metadata: {rf}")

            model = str(data["model"])
            aug = str(data["augmentation"])
            seed = int(data["seed"]) if data.get("seed") is not None else None

            clean_fa = data.get("clean_board_false_alarms")
            if isinstance(clean_fa, dict):
                data["clean_false_alarm_rate"] = clean_fa.get("false_alarm_rate")
                data["clean_mean_fp_per_image"] = clean_fa.get("mean_fp_per_clean_image")

            train_meta, epoch_history = _load_training_meta(model, aug, seed)
            data.update(train_meta)

            if epoch_history:
                hist_key = f"{model}/{aug}/seed_{seed}" if seed is not None else f"{model}/{aug}"
                history[hist_key] = epoch_history

            per_seed_rows.append(data)
            grouped[(model, aug)].append(data)

        summary_rows = [_summarize_group(model, aug, grouped[(model, aug)]) for model, aug in sorted(grouped.keys())]

        # Attach latency benchmark and model complexity if produced by s4_evaluate
        latency_path = resolved_input / LATENCY_FILENAME
        latency_data = json.loads(latency_path.read_text(encoding="utf-8")) if latency_path.exists() else {}
        complexity_path = resolved_input / COMPLEXITY_FILENAME
        complexity_data = json.loads(complexity_path.read_text(encoding="utf-8")) if complexity_path.exists() else {}

        if latency_data:
            for row in summary_rows:
                m = row["model"]
                if m in latency_data:
                    row["benchmark_forward_ms"] = latency_data[m]["forward_postprocess"]["mean_ms"]
                    row["benchmark_forward_std_ms"] = latency_data[m]["forward_postprocess"]["std_ms"]
                    row["benchmark_e2e_ms"] = latency_data[m]["end_to_end_with_disk_io"]["mean_ms"]

        if complexity_data:
            for row in summary_rows:
                m = row["model"]
                if m in complexity_data:
                    row["params_m"] = complexity_data[m]["params_m"]
                    row["gflops"] = complexity_data[m]["gflops"]

        aggregated: dict[str, Any] = {
            "rows": summary_rows,
            "summary_rows": summary_rows,
            "per_seed_rows": per_seed_rows,
            "columns": list(summary_rows[0].keys()) if summary_rows else [],
            "history": history,
            "latency_benchmark": latency_data,
            "model_complexity": complexity_data,
        }

        resolved_output.parent.mkdir(parents=True, exist_ok=True)
        resolved_output.write_text(json.dumps(aggregated, indent=2, default=str), encoding="utf-8")
        logger.info(
            "aggregation_complete",
            summary_rows=len(summary_rows),
            per_seed_rows=len(per_seed_rows),
            history_keys=len(history),
        )
        return aggregated

    return run_cached_step(
        step_name="aggregate",
        target_path=resolved_output,
        fn=_aggregate,
        force=force,
        loader=lambda p: json.loads(p.read_text(encoding="utf-8")),
        fingerprint=config_fingerprint({"results_dir": str(resolved_input)}),
    )


if __name__ == "__main__":
    from src.cli_helpers import standalone_main
    from src.config import S5Config

    standalone_main(
        config_model=S5Config,
        run_fn=lambda cfg: aggregate_results(cfg.results_dir or S4_OUTPUT, None, force=True),
        description="Aggregate multi-seed evaluation results",
        skip_fields=["analysis"],
    )
