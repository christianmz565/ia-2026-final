"""s5_analysis pipeline — multi-seed aggregation -> paired uncertainty -> contrast/SNR -> figures.

Standalone usage:
    uv run python -m src.s5_analysis.pipeline
"""

from __future__ import annotations

import structlog

from src.config import S5Config
from src.constants import (
    S4_OUTPUT,
    S5_OUTPUT,
    SIGNAL_ANALYSIS_FILENAME,
    SPLIT_DATASET,
    TEST_SPLIT,
    UNCERTAINTY_FILENAME,
)
from src.s5_analysis.aggregate import aggregate_results
from src.s5_analysis.figures import generate_figures
from src.s5_analysis.signal_analysis import analyze_defect_signal
from src.s5_analysis.uncertainty import run_uncertainty_analysis

logger = structlog.get_logger(__name__)


def run_pipeline(config: S5Config | None = None) -> None:
    """Run the full Stage 5 analysis pipeline."""
    config = config or S5Config()
    results_dir = config.results_dir or S4_OUTPUT
    logger.info("s5_pipeline_start", results_dir=str(results_dir))

    aggregated = aggregate_results(
        results_dir=results_dir,
        output_path=S5_OUTPUT / "aggregated.json",
        force=True,
    )

    uncertainty = None
    if config.analysis.run_uncertainty:
        uncertainty = run_uncertainty_analysis(
            aggregated=aggregated,
            results_dir=results_dir,
            ground_truth=SPLIT_DATASET / TEST_SPLIT / "_annotations.coco.json",
            output_path=S5_OUTPUT / UNCERTAINTY_FILENAME,
        )

    signal_report = None
    if config.analysis.run_signal_analysis:
        signal_report = analyze_defect_signal(
            split_dir=SPLIT_DATASET / TEST_SPLIT,
            aggregated=aggregated,
            output_path=S5_OUTPUT / SIGNAL_ANALYSIS_FILENAME,
        )

    generate_figures(
        aggregated=aggregated,
        output_dir=S5_OUTPUT / "figures",
        config=config.analysis,
        uncertainty=uncertainty,
        signal_report=signal_report,
        force=True,
    )

    logger.info("s5_pipeline_complete")


if __name__ == "__main__":
    from src.cli_helpers import standalone_main

    standalone_main(
        config_model=S5Config,
        run_fn=run_pipeline,
        description="s5_analysis pipeline",
        skip_fields=["analysis", "results_dir"],
    )
