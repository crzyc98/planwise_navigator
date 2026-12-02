"""Load and validate optimizer YAML specifications."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

import yaml
from pydantic import ValidationError

from .design_space import LEVER_REGISTRY
from .metrics import OBJECTIVE_METRICS, SUPPORTED_METRICS
from .models import MAX_LEVER_CHOICES, MAX_LEVERS, OptimizerSpec

__all__ = [
    "MAX_LEVERS",
    "MAX_LEVER_CHOICES",
    "OptimizerSpecError",
    "dump_resolved_spec",
    "load_spec",
    "parse_spec",
    "validate_spec",
]


class OptimizerSpecError(ValueError):
    """A specific user-correctable optimizer specification error."""


def load_spec(path: Path | str) -> OptimizerSpec:
    """Parse and fully validate one optimizer YAML file before any run starts."""
    spec_path = Path(path)
    if not spec_path.exists():
        raise OptimizerSpecError(f"optimizer spec not found: {spec_path}")
    return parse_spec(
        spec_path.read_text(encoding="utf-8"), source=f"optimizer spec {spec_path}"
    )


def parse_spec(
    raw: str | Mapping[str, object], *, source: str = "optimizer spec"
) -> OptimizerSpec:
    """Parse YAML text or an already-decoded mapping into a validated spec.

    The CLI and API share this, so both apply the same limits and messages.
    """
    data = _load_yaml(raw, source) if isinstance(raw, str) else raw
    if not isinstance(data, Mapping):
        raise OptimizerSpecError("optimizer spec root must be a mapping")
    try:
        spec = OptimizerSpec.model_validate(dict(data))
    except ValidationError as exc:
        raise OptimizerSpecError(f"invalid optimizer spec: {exc}") from exc
    return validate_spec(spec)


def validate_spec(spec: OptimizerSpec) -> OptimizerSpec:
    """Validate registered levers and the shared metric vocabulary.

    Lever, choice and constraint counts are bounded by the models themselves.
    """
    for lever in spec.design_space.levers:
        if lever.name not in LEVER_REGISTRY:
            raise OptimizerSpecError(f"unknown optimizer lever '{lever.name}'")
    for objective in spec.objective.objectives:
        if objective.metric not in OBJECTIVE_METRICS:
            raise OptimizerSpecError(_unknown_metric_message(objective.metric))
    for constraint in spec.objective.constraints:
        if constraint.metric not in SUPPORTED_METRICS:
            raise OptimizerSpecError(_unknown_metric_message(constraint.metric))
    return spec


def _load_yaml(text: str, source: str) -> object:
    """Load YAML that uses no anchors or aliases, so it cannot expand."""
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                raise OptimizerSpecError(
                    "optimizer spec must not use YAML anchors or aliases"
                )
        return yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise OptimizerSpecError(f"invalid YAML in {source}: {exc}") from exc


def dump_resolved_spec(spec: OptimizerSpec, path: Path) -> None:
    """Write the validated, baseline-resolved request as YAML."""
    path.write_text(
        yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )


def _unknown_metric_message(metric: str) -> str:
    supported = ", ".join(SUPPORTED_METRICS)
    return f"unknown optimizer metric '{metric}'; supported metrics: {supported}"
