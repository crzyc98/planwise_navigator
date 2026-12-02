"""Load and validate optimizer YAML specifications."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

import yaml
from pydantic import ValidationError

from .design_space import LEVER_REGISTRY
from .metrics import OBJECTIVE_METRICS, SUPPORTED_METRICS
from .models import LeverSpec, OptimizerSpec

MAX_LEVERS = 8
# A lever with more distinct values than this is better declared continuous.
MAX_LEVER_CHOICES = 100
# Product of every discrete lever's choice count: room for all eight levers
# with ten choices each. Sampling never builds the grid; this bounds the spec.
MAX_DISCRETE_GRID_SIZE = 100_000_000


class OptimizerSpecError(ValueError):
    """A specific user-correctable optimizer specification error."""


def load_spec(path: Path | str) -> OptimizerSpec:
    """Parse and fully validate one optimizer YAML file before any run starts."""
    spec_path = Path(path)
    if not spec_path.exists():
        raise OptimizerSpecError(f"optimizer spec not found: {spec_path}")
    try:
        raw = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise OptimizerSpecError(
            f"invalid YAML in optimizer spec {spec_path}: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise OptimizerSpecError("optimizer spec root must be a mapping")
    try:
        spec = OptimizerSpec.model_validate(dict(raw))
    except ValidationError as exc:
        raise OptimizerSpecError(f"invalid optimizer spec: {exc}") from exc
    return validate_spec(spec)


def validate_spec(spec: OptimizerSpec) -> OptimizerSpec:
    """Validate registered levers and the shared metric vocabulary."""
    if len(spec.design_space.levers) > MAX_LEVERS:
        raise OptimizerSpecError(
            f"design_space declares {len(spec.design_space.levers)} levers; v1 supports at most {MAX_LEVERS}"
        )
    for lever in spec.design_space.levers:
        if lever.name not in LEVER_REGISTRY:
            raise OptimizerSpecError(f"unknown optimizer lever '{lever.name}'")
    _validate_discrete_size(spec.design_space.levers)
    for objective in spec.objective.objectives:
        if objective.metric not in OBJECTIVE_METRICS:
            raise OptimizerSpecError(_unknown_metric_message(objective.metric))
    for constraint in spec.objective.constraints:
        if constraint.metric not in SUPPORTED_METRICS:
            raise OptimizerSpecError(_unknown_metric_message(constraint.metric))
    return spec


def _validate_discrete_size(levers: tuple[LeverSpec, ...]) -> None:
    """Bound each discrete lever's choices and the grid they span together."""
    grid_size = 1
    for lever in levers:
        if lever.kind != "discrete":
            continue
        choice_count = len(lever.choices or ())
        if choice_count > MAX_LEVER_CHOICES:
            raise OptimizerSpecError(
                f"discrete lever '{lever.name}' declares {choice_count} choices; "
                f"at most {MAX_LEVER_CHOICES} are supported (use a continuous "
                "lever for a wide range)"
            )
        grid_size *= choice_count
    if grid_size > MAX_DISCRETE_GRID_SIZE:
        raise OptimizerSpecError(
            f"discrete levers span {grid_size:,} combinations; at most "
            f"{MAX_DISCRETE_GRID_SIZE:,} are supported (declare fewer choices)"
        )


def dump_resolved_spec(spec: OptimizerSpec, path: Path) -> None:
    """Write the validated, baseline-resolved request as YAML."""
    path.write_text(
        yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )


def _unknown_metric_message(metric: str) -> str:
    supported = ", ".join(SUPPORTED_METRICS)
    return f"unknown optimizer metric '{metric}'; supported metrics: {supported}"
