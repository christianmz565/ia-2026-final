"""Global pipeline CLI with per-section flag passthrough.

Usage:
    uv run python -m src
    uv run python -m src --only s1_prepare s2_augments
    uv run python -m src --s3_train seeds=42,43,44
    uv run python -m src --log_level DEBUG
"""

from __future__ import annotations

import argparse
from typing import Any

import structlog

from src.config import PipelineConfig
from src.logging import configure_logging

logger = structlog.get_logger(__name__)

ALL_SECTIONS = [
    "s1_prepare",
    "s2_augments",
    "s3_train",
    "s4_evaluate",
    "s5_analysis",
]

PIPELINE_MODULES = {
    "s1_prepare": "src.s1_prepare.pipeline",
    "s2_augments": "src.s2_augments.pipeline",
    "s3_train": "src.s3_train.pipeline",
    "s4_evaluate": "src.s4_evaluate.pipeline",
    "s5_analysis": "src.s5_analysis.pipeline",
}


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser with per-section nested flags."""
    parser = argparse.ArgumentParser(
        prog="src",
        description="Wood Surface Defect Detection — Data Augmentation Benchmark Pipeline",
    )

    parser.add_argument(
        "--only",
        nargs="+",
        choices=ALL_SECTIONS,
        default=None,
        help="Run only the specified section(s).",
    )
    parser.add_argument(
        "--log_level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Log level for structlog.",
    )

    for section in ALL_SECTIONS:
        parser.add_argument(
            f"--{section}",
            nargs="*",
            help=f"Flags for the {section} section (key=value pairs).",
        )

    return parser


def _coerce_scalar(raw: str) -> Any:
    """Coerce a CLI scalar token to bool, int, float, or str."""
    low = raw.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    try:
        return int(raw)
    except ValueError:
        try:
            return float(raw)
        except ValueError:
            return raw


def _parse_section_flags(section: str, raw_flags: list[str] | None) -> dict[str, Any]:
    """Parse ``key=value`` pairs from a section's args into a nested dict.

    Supports scalar overrides and comma-separated lists (including int lists such
    as ``seeds=42,43,44``). Raises ``ValueError`` on malformed tokens.
    """
    if not raw_flags:
        return {}

    overrides: dict[str, Any] = {}
    for token in raw_flags:
        if "=" not in token:
            raise ValueError(f"Invalid override for --{section}: {token!r} (expected key=value)")
        key, value = token.split("=", 1)
        parts = key.split(".")

        if "," in value:
            coerced: Any = [_coerce_scalar(v.strip()) for v in value.split(",") if v.strip()]
        else:
            coerced = _coerce_scalar(value)

        d = overrides
        for part in parts[:-1]:
            d = d.setdefault(part, {})
        d[parts[-1]] = coerced

    return overrides


def _coerce_for_target(target_val: Any, incoming: Any) -> Any:
    """Coerce an override value to match the container type of ``target_val``."""
    if isinstance(target_val, list):
        if isinstance(incoming, list):
            if target_val and isinstance(target_val[0], int):
                return [int(item) for item in incoming]
            return incoming
        if isinstance(incoming, int) and target_val and isinstance(target_val[0], int):
            return [incoming]
        if isinstance(incoming, str):
            items = [item.strip() for item in incoming.split(",") if item.strip()]
            if target_val and isinstance(target_val[0], int):
                return [int(item) for item in items]
            return items
        return [incoming]
    return incoming


def _apply_overrides(config: PipelineConfig, section: str, overrides: dict[str, Any]) -> None:
    """Deep-merge overrides into a section of the config with strict field validation."""
    section_model = getattr(config, section)
    for key, value in overrides.items():
        if not hasattr(section_model, key):
            raise AttributeError(f"Unknown config field {key!r} on section {section!r}")
        current = getattr(section_model, key)
        if isinstance(value, dict) and hasattr(current, "model_dump"):
            for k, v in value.items():
                if not hasattr(current, k):
                    raise AttributeError(f"Unknown config field {k!r} on {section}.{key}")
                target_val = getattr(current, k)
                setattr(current, k, _coerce_for_target(target_val, v))
        else:
            setattr(section_model, key, _coerce_for_target(current, value))


def _run_section(section: str, config: PipelineConfig) -> None:
    """Import and run a single section's pipeline."""
    import importlib

    module_path = PIPELINE_MODULES[section]
    logger.info("pipeline_section_start", section=section, module=module_path)

    mod = importlib.import_module(module_path)
    section_config = getattr(config, section)

    from src.utils import seed_all

    seed_all()

    mod.run_pipeline(section_config)

    logger.info("pipeline_section_complete", section=section)


def main() -> None:
    """Entry point for the global pipeline."""
    parser = _build_parser()
    args = parser.parse_args()

    configure_logging(args.log_level)

    config = PipelineConfig(log_level=args.log_level)

    for section in ALL_SECTIONS:
        raw = getattr(args, section, None)
        if raw:
            overrides = _parse_section_flags(section, raw)
            if overrides:
                _apply_overrides(config, section, overrides)
                logger.debug("section_overrides", section=section, overrides=overrides)

    sections_to_run = args.only or ALL_SECTIONS

    logger.info(
        "pipeline_start",
        sections=sections_to_run,
        log_level=args.log_level,
    )

    for section in sections_to_run:
        _run_section(section, config)

    logger.info("pipeline_complete")


if __name__ == "__main__":
    main()
