"""Persistent calibration job response models."""

from datetime import datetime
from typing import List, Literal, Optional

from planalign_orchestrator.calibration_optimizer import (
    AutoCalibrationResult,
    AutoCalibrationSettings,
    OutcomeStatus,
    SearchMode,
)
from planalign_orchestrator.calibration_runner import PerYearCompensationResult

from .base import APIModel


class CalibrationContext(APIModel):
    """PII-safe identity of the exact target and matched source run."""

    workspace_id: str
    scenario_id: Optional[str] = None
    source_scenario_id: str
    source_run_id: str
    config_fingerprint: str
    census_fingerprint: str
    random_seed: int
    start_year: int
    end_year: int


JobKind = Literal["run", "optimize"]
JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]


class CalibrationJob(APIModel):
    """Status/result record for a background calibration job."""

    run_id: str
    kind: JobKind
    status: JobStatus
    created_at: datetime
    completed_at: Optional[datetime] = None
    # Populated on completion: `results` for kind="run", `outcome` for "optimize".
    results: Optional[List[PerYearCompensationResult]] = None
    outcome: Optional[AutoCalibrationResult] = None
    context: Optional["CalibrationContext"] = None
    # What an optimize job was asked to solve, so a run without an outcome can
    # still show its targets. Missing on records saved by earlier releases.
    settings: Optional[AutoCalibrationSettings] = None
    # When this run's result was last applied to the workspace and every scenario.
    applied_at: Optional[datetime] = None
    # Populated on failure; error_status carries the HTTP-equivalent code the
    # old sync endpoints returned (409 prerequisite guard, 500 unexpected).
    error: Optional[str] = None
    error_status: Optional[int] = None


def _with_offset(value: Optional[datetime]) -> Optional[datetime]:
    """Job records hold server-local times without an offset; add it for browsers."""
    return value.astimezone() if value else None


class CalibrationRunSummary(APIModel):
    """One row of the recent-runs list, without per-year results or iterations."""

    run_id: str
    kind: JobKind
    status: JobStatus
    created_at: datetime
    completed_at: Optional[datetime] = None
    context: Optional[CalibrationContext] = None
    search_mode: Optional[SearchMode] = None
    # Decimal rates, as in the settings (0.03 = 3%/yr).
    target_workforce_growth: Optional[float] = None
    target_comp_growth: Optional[float] = None
    outcome_status: Optional[OutcomeStatus] = None
    max_abs_error_pct: Optional[float] = None
    error: Optional[str] = None
    applied_at: Optional[datetime] = None
    # Whether apply would accept this run now; null without a result to apply.
    matches_current: Optional[bool] = None

    @classmethod
    def from_job(
        cls, job: CalibrationJob, matches_current: Optional[bool]
    ) -> "CalibrationRunSummary":
        outcome = job.outcome
        settings = job.settings or (outcome.settings if outcome else None)
        return cls(
            run_id=job.run_id,
            kind=job.kind,
            status=job.status,
            created_at=job.created_at.astimezone(),
            completed_at=_with_offset(job.completed_at),
            context=job.context,
            search_mode=settings.search_mode if settings else None,
            target_workforce_growth=(
                settings.target_workforce_growth if settings else None
            ),
            target_comp_growth=settings.target_comp_growth if settings else None,
            outcome_status=outcome.status if outcome else None,
            max_abs_error_pct=outcome.max_abs_error_pct if outcome else None,
            error=job.error,
            applied_at=_with_offset(job.applied_at),
            matches_current=matches_current,
        )
