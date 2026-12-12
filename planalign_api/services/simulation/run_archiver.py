"""Post-simulation run archival: metadata, database validation, Excel export, retention."""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import yaml  # type: ignore[import]  # types-PyYAML not in CI deps

from planalign_core.constants import DATABASE_FILENAME, STATUS_COMPLETED
from planalign_orchestrator.config.export import resolve_effective_core_contribution
from planalign_orchestrator.config.workforce import (
    validate_core_hired_on_or_after,
    validate_match_hired_on_or_after,
)

from ...constants import DEFAULT_MAX_RUNS_PER_SCENARIO
from ...storage.workspace_storage import WorkspaceStorage
from ..duckdb_access import open_result_database
from .result_handlers import export_results_to_excel

logger = logging.getLogger(__name__)


def archive_run(
    *,
    scenario_path: Path,
    run_id: str,
    scenario_id: str,
    scenario_name: str,
    workspace_id: str,
    config: Dict[str, Any],
    start_time: datetime,
    elapsed_seconds: float,
    start_year: int,
    end_year: int,
    events_generated: int,
    seed: int,
    run_dir: Optional[Path] = None,
    finalize_provenance: Optional[Callable[[], None]] = None,
) -> None:
    """Persist run artifacts (config, metadata) and validate the run database.

    This is the promotion-critical path: it must complete (fast) before the
    caller flips ``current_result`` and reports the run as completed. Excel
    export is deliberately NOT done here — see ``export_run_excel``.

    Args:
        scenario_path: Root path of the scenario directory.
        run_id: Unique run identifier.
        scenario_id: Scenario identifier.
        scenario_name: Human-readable scenario name.
        workspace_id: Workspace identifier.
        config: Full simulation configuration dict.
        start_time: When the simulation started.
        elapsed_seconds: Total runtime in seconds.
        start_year: First simulation year.
        end_year: Last simulation year.
        events_generated: Total events generated.
        seed: Random seed used.
        run_dir: Pre-created run directory (created early for log persistence).
            If omitted, computed as scenario_path/runs/run_id.
    """
    if run_dir is None:
        run_dir = scenario_path / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    # Save config YAML
    _save_config(run_dir, config)

    # Save run metadata
    _save_metadata(
        run_dir,
        run_id=run_id,
        scenario_id=scenario_id,
        scenario_name=scenario_name,
        workspace_id=workspace_id,
        start_time=start_time,
        elapsed_seconds=elapsed_seconds,
        start_year=start_year,
        end_year=end_year,
        events_generated=events_generated,
        seed=seed,
    )
    if finalize_provenance is not None:
        finalize_provenance()

    run_database = run_dir / DATABASE_FILENAME
    if not run_database.is_file():
        raise FileNotFoundError(f"run-local database is missing: {run_database}")
    try:
        with open_result_database(str(run_database)) as connection:
            connection.execute("SELECT 1").fetchone()
    except Exception as exc:
        raise RuntimeError("run-local database is not readable") from exc


def export_run_excel(
    *,
    scenario_path: Path,
    scenario_name: str,
    config: Dict[str, Any],
    seed: int,
    run_dir: Path,
) -> Optional[Path]:
    """Export run results to Excel — a non-critical, potentially slow artifact.

    For large populations this can take minutes (pandas/openpyxl writing and
    formatting hundreds of thousands of rows). It must run AFTER the caller
    has already promoted the result and reported the run completed, or the
    UI appears stuck for the entire export duration with no progress signal.
    """
    excel_path = export_results_to_excel(
        scenario_path=scenario_path,
        scenario_name=scenario_name,
        config=config,
        seed=seed,
        run_dir=run_dir,
    )
    if excel_path:
        logger.info(f"Excel export created: {excel_path}")
    else:
        logger.warning("Excel export skipped or failed")
    return excel_path


def archive_failed_run(
    *,
    scenario_path: Path,
    run_id: str,
    scenario_id: str,
    scenario_name: str,
    workspace_id: str,
    config: Dict[str, Any],
    start_time: datetime,
    run_status: str,
    error_message: Optional[str] = None,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
    run_dir: Optional[Path] = None,
) -> None:
    """Persist metadata for a failed/cancelled run (feature 094).

    Without metadata the run directory is invisible to the run-history
    endpoints, which hides the simulation.log and the failure reason.
    No database copy or Excel export is attempted — results are not valid.
    """
    if run_dir is None:
        run_dir = scenario_path / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    _save_config(run_dir, config)
    _save_metadata(
        run_dir,
        run_id=run_id,
        scenario_id=scenario_id,
        scenario_name=scenario_name,
        workspace_id=workspace_id,
        start_time=start_time,
        elapsed_seconds=(datetime.now() - start_time).total_seconds(),
        start_year=start_year,
        end_year=end_year,
        events_generated=0,
        seed=config.get("simulation", {}).get("random_seed"),
        run_status=run_status,
        error_message=error_message,
    )
    logger.info(f"Archived {run_status} run metadata for {run_id}")


def prune_old_runs(
    storage: WorkspaceStorage,
    workspace_id: str,
    scenario_id: str,
    config: Dict[str, Any],
) -> None:
    """Remove old runs beyond the retention limit.

    Args:
        storage: Workspace storage instance.
        workspace_id: Workspace identifier.
        scenario_id: Scenario identifier.
        config: Simulation configuration (reads ``storage.max_runs_per_scenario``).
    """
    try:
        storage_config = config.get("storage", {})
        max_runs = int(
            storage_config.get("max_runs_per_scenario", DEFAULT_MAX_RUNS_PER_SCENARIO)
        )
        cleanup_result = storage.cleanup_old_runs(
            workspace_id, scenario_id, max_runs=max_runs
        )
        if cleanup_result["removed_count"] > 0:
            freed_mb = cleanup_result["bytes_freed"] / (1024 * 1024)
            logger.info(
                f"Run retention: pruned {cleanup_result['removed_count']} old run(s), "
                f"freed {freed_mb:.1f}MB"
            )
    except Exception as e:
        logger.warning(f"Run retention cleanup failed (non-fatal): {e}")


# -- private helpers ----------------------------------------------------------


def _effective_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve `dc_plan` into the canonical block before archiving (#523).

    A Studio-configured design lives in `dc_plan`, leaving
    `employer_core_contribution` at the base-config defaults. Archiving the
    merged config verbatim therefore records a design the run never used. This
    applies the same precedence the engine does, so the audit artifact states
    what actually ran. Resolution is confined to the archive: the merged config
    the engine sees is untouched, so `config_fingerprint` is unaffected.
    """
    dc_plan = config.get("dc_plan")
    has_other_core_keys = isinstance(dc_plan, dict) and any(
        key.startswith("core_") and key != "core_hired_on_or_after" for key in dc_plan
    )
    effective = config
    if has_other_core_keys:
        resolved = resolve_effective_core_contribution(config)
        if resolved:
            effective = dict(effective)
            core = dict(effective.get("employer_core_contribution") or {})
            core.update(resolved)
            effective["employer_core_contribution"] = core
    return apply_effective_hire_date_cutoffs(effective)


def _remove_engine_cutoff(effective: Dict[str, Any], section_key: str) -> None:
    raw_section = effective.get(section_key)
    if not isinstance(raw_section, dict):
        return
    raw_eligibility = raw_section.get("eligibility")
    if (
        not isinstance(raw_eligibility, dict)
        or "hired_on_or_after" not in raw_eligibility
    ):
        return
    section = dict(raw_section)
    eligibility = dict(raw_eligibility)
    eligibility.pop("hired_on_or_after", None)
    section["eligibility"] = eligibility
    effective[section_key] = section


def _set_engine_cutoff(
    effective: Dict[str, Any], section_key: str, cutoff: str
) -> None:
    section = dict(effective.get(section_key) or {})
    eligibility = dict(section.get("eligibility") or {})
    eligibility["hired_on_or_after"] = cutoff
    section["eligibility"] = eligibility
    effective[section_key] = section


def _with_effective_cutoff(
    config: Dict[str, Any],
    *,
    section_key: str,
    dc_plan_key: str,
    resolver: Callable[[Any, Any], Optional[str]],
) -> Dict[str, Any]:
    """Record the effective hire-date cutoff and drop cleared Studio keys (#1427).

    When ``dc_plan.<dc_plan_key>`` is present, resolves the cutoff through the
    shared engine validator: a set date is recorded under both
    ``<section_key>.eligibility.hired_on_or_after`` and ``dc_plan.<dc_plan_key>``;
    a null or blank value removes both keys so a cleared override archives
    identically to an omitted cutoff. Without that key the config is untouched.
    """
    dc_plan = config.get("dc_plan")
    if not isinstance(dc_plan, dict) or dc_plan_key not in dc_plan:
        return config
    cutoff = resolver(config.get(section_key), dc_plan)
    effective = dict(config)
    updated_dc = dict(dc_plan)
    if cutoff is None:
        updated_dc.pop(dc_plan_key, None)
        _remove_engine_cutoff(effective, section_key)
    else:
        updated_dc[dc_plan_key] = cutoff
        _set_engine_cutoff(effective, section_key, cutoff)
    effective["dc_plan"] = updated_dc
    return effective


def apply_effective_hire_date_cutoffs(config: Dict[str, Any]) -> Dict[str, Any]:
    """Apply Studio core and match hire-date cutoff precedence without mutating input."""
    effective = _with_effective_cutoff(
        config,
        section_key="employer_match",
        dc_plan_key="match_hired_on_or_after",
        resolver=validate_match_hired_on_or_after,
    )
    return _with_effective_cutoff(
        effective,
        section_key="employer_core_contribution",
        dc_plan_key="core_hired_on_or_after",
        resolver=validate_core_hired_on_or_after,
    )


def _save_config(run_dir: Path, config: Dict[str, Any]) -> None:
    try:
        config_path = run_dir / "config.yaml"
        _atomic_write_text(
            config_path,
            yaml.dump(
                _effective_config(config), default_flow_style=False, sort_keys=False
            ),
        )
        logger.debug(f"Config YAML saved to: {config_path}")
    except Exception as e:
        logger.warning(f"Failed to save config YAML: {e}")


def _save_metadata(
    run_dir: Path,
    *,
    run_id: str,
    scenario_id: str,
    scenario_name: str,
    workspace_id: str,
    start_time: datetime,
    elapsed_seconds: float,
    start_year: Optional[int],
    end_year: Optional[int],
    events_generated: int,
    seed: Optional[int],
    run_status: str = STATUS_COMPLETED,
    error_message: Optional[str] = None,
) -> None:
    run_metadata = {
        "run_id": run_id,
        "scenario_id": scenario_id,
        "scenario_name": scenario_name,
        "workspace_id": workspace_id,
        "started_at": start_time.isoformat(),
        "completed_at": datetime.now().isoformat(),
        "duration_seconds": elapsed_seconds,
        "start_year": start_year,
        "end_year": end_year,
        "events_generated": events_generated,
        "seed": seed,
        "status": run_status,
        "error_message": error_message,
    }
    metadata_path = run_dir / "run_metadata.json"
    _atomic_write_text(metadata_path, json.dumps(run_metadata, indent=2) + "\n")
    logger.debug(f"Run metadata saved to: {metadata_path}")


def _atomic_write_text(path: Path, payload: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
