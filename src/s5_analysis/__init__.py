"""s5_analysis — Multi-seed aggregation, paired cluster uncertainty, contrast/SNR, and figures."""

from src.s5_analysis.aggregate import aggregate_results
from src.s5_analysis.figures import generate_figures
from src.s5_analysis.signal_analysis import analyze_defect_signal
from src.s5_analysis.uncertainty import paired_cluster_bootstrap_and_permutation, run_uncertainty_analysis

__all__ = [
    "aggregate_results",
    "analyze_defect_signal",
    "generate_figures",
    "paired_cluster_bootstrap_and_permutation",
    "run_uncertainty_analysis",
]
