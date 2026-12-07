"""Make an extracted workspace archive safe to adopt as a new workspace.

Archives move results between machines, so run databases, finished fit
packs and fit history are kept. What only made sense on the machine that
wrote the archive is dropped: process and cleanup records, job scratch, and
jobs that had not finished. Records are repaired so the new workspace reads
like one this API wrote, and stored ids that would build paths are checked.
"""

from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Optional, TypeVar

import yaml  # type: ignore[import]  # types-PyYAML not in CI deps
from pydantic import BaseModel, ValidationError

from ..models.ensemble_job import TERMINAL_STATUSES as ENSEMBLE_TERMINAL
from ..models.ensemble_job import EnsembleJob
from ..models.param_fit import TERMINAL_STATUSES as FIT_TERMINAL
from ..models.param_fit import ParamFitJob
from ..models.scenario import Scenario
from ..models.studio_config import validate_studio_config
from ..models.workspace import Workspace
from .ensemble_jobs import store as ensemble_store
from .param_fit import jobs as fit_store
from .client_paths import map_census_paths
from .file_service import FileService
from .import_service import path_after_last_data_dir
from .path_guard import is_safe_path_component
from .seed_config_validator import read_stored_hazard_numbers

logger = logging.getLogger(__name__)

RUNTIME_FILES = frozenset({"process.json", "cleanup.json"})
_SCENARIO_STATUSES = frozenset(
    {"not_run", "queued", "running", "completed", "failed", "cancelled"}
)
_INTERRUPTED_STATUSES = frozenset({"queued", "running"})
_RUN_ID_FIELDS = ("last_run_id", "selected_result_run_id")
# Optional fields an unreadable value is reset for, rather than refusing.
_CLEARABLE_FIELDS: dict[str, Callable[[], Any]] = {
    "description": lambda: None,
    "config_overrides": dict,
    "provenance": lambda: None,
    "results_summary": lambda: None,
}
_Record = TypeVar("_Record", bound=BaseModel)


@dataclass(frozen=True)
class _JobKind:
    """Where one kind of job keeps its records, and how a record is adopted."""

    dirname: str
    filename: str
    work_dirname: str
    adopt: Callable[[Path], Optional[BaseModel]]


def prepare_imported_workspace(
    extracted: Path,
    destination: Path,
    workspace_id: str,
    name: str,
    warnings: list[str],
) -> None:
    """Repair records and drop runtime state in ``extracted`` before it is copied.

    ``destination`` is where the workspace will live, so kept job records can
    point at their own files. What was dropped or reset is added to
    ``warnings``.

    Raises:
        ValueError: A workspace or scenario record cannot be repaired.
    """
    for folder in ("scenarios", fit_store.JOBS_DIRNAME, ensemble_store.JOBS_DIRNAME):
        _require_kind(extracted / folder, Path.is_dir, f"{folder} folder")
    _check_base_config(extracted / "base_config.yaml")
    source_id = _source_workspace_id(extracted / "workspace.json")
    _repair_workspace_json(extracted / "workspace.json", workspace_id, name, warnings)
    scenarios = extracted / "scenarios"
    if scenarios.is_dir():
        for scenario_dir in sorted(scenarios.iterdir()):
            if _is_stray_folder(scenario_dir):
                # e.g. .ipynb_checkpoints or __MACOSX: not a scenario at all.
                _remove(scenario_dir)
                warnings.append(f"Skipped folder scenarios/{scenario_dir.name}")
            elif scenario_dir.is_dir():
                _repair_scenario_json(scenario_dir, workspace_id, warnings)
    _point_census_at_own_copy(extracted, destination, source_id)
    dropped = sum(
        _keep_finished_jobs(extracted / kind.dirname, kind)
        for kind in _job_kinds(workspace_id, destination)
    )
    if dropped > 0:
        warnings.append(
            f"Skipped {dropped} unfinished or unreadable job(s) from the archive"
        )


# -- census paths ------------------------------------------------------------


def _source_workspace_id(path: Path) -> Optional[str]:
    """The id the archive's workspace had where it was exported, if readable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    found = data.get("id") if isinstance(data, dict) else None
    return found if isinstance(found, str) and found else None


def _point_census_at_own_copy(
    extracted: Path, destination: Path, source_id: Optional[str]
) -> None:
    """Rewrite census paths to the copy of the census the archive carries (#1349).

    A stored census path names the exporting workspace, on its machine and
    under its workspaces root. It is rewritten to the same file in
    ``destination``: the part after its last ``data`` folder, as imported
    file records are re-rooted. Only a relative ``data/...`` path, or one
    whose folder before ``data`` is the exporting workspace's id, is
    rewritten, and only when the archive holds that file with a census file
    type; anything else is left as it was, and runs refuse it.
    """
    own = destination.parent.resolve() / destination.name

    def rewrite(stored: str) -> str:
        return _own_copy(stored, extracted, own, source_id) or stored

    _rewrite_yaml(extracted / "base_config.yaml", rewrite)
    scenarios = extracted / "scenarios"
    if not scenarios.is_dir():
        return
    for scenario_dir in sorted(scenarios.iterdir()):
        if scenario_dir.is_dir() and not scenario_dir.is_symlink():
            _rewrite_scenario_overrides(scenario_dir / "scenario.json", rewrite)
            _rewrite_yaml(scenario_dir / "overrides.yaml", rewrite)


def _own_copy(
    stored: str, extracted: Path, own: Path, source_id: Optional[str]
) -> Optional[str]:
    """The stored form of ``stored``'s copy in the new workspace, if it has one."""
    if "\x00" in stored:
        return None
    tail = path_after_last_data_dir(stored)
    suffix = PurePosixPath(tail[-1]).suffix.lower() if tail else ""
    if suffix not in FileService.SUPPORTED_EXTENSIONS:
        return None
    pure = PureWindowsPath(stored) if "\\" in stored else PurePosixPath(stored)
    before = pure.parts[: len(pure.parts) - len(tail) - 1]
    if ".." in pure.parts or not _names_exporting_workspace(pure, before, source_id):
        return None  # a census in some other workspace: not in this archive
    data = extracted / "data"
    copy = data.joinpath(*tail)
    try:
        inside = copy.resolve().is_relative_to(data.resolve())
        found = inside and not copy.is_symlink() and copy.is_file()
    except OSError:
        found = False
    return str(own.joinpath("data", *tail)) if found else None


def _names_exporting_workspace(
    pure: PurePosixPath | PureWindowsPath,
    before: tuple[str, ...],
    source_id: Optional[str],
) -> bool:
    """Whether the folders before ``data`` name the workspace that was exported.

    A relative ``data/...`` path names it. Without the exporting workspace's
    id nothing else can be told apart from a path into another workspace.
    """
    if not before:
        return not pure.is_absolute()
    return source_id is not None and before[-1] == source_id


def _rewrite_yaml(path: Path, rewrite: Callable[[str], str]) -> None:
    if path.is_symlink() or not path.is_file():
        return
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return  # base_config.yaml was checked; overrides.yaml is only a copy
    if not isinstance(config, dict):
        return
    mapped = map_census_paths(config, rewrite)
    if mapped != config:
        path.write_text(yaml.dump(mapped, default_flow_style=False), encoding="utf-8")


def _rewrite_scenario_overrides(path: Path, rewrite: Callable[[str], str]) -> None:
    if path.is_symlink() or not path.is_file():
        return
    data = _read_record(path, f"scenarios/{path.parent.name}/scenario.json")
    overrides = data.get("config_overrides")
    if isinstance(overrides, dict):
        mapped = map_census_paths(overrides, rewrite)
        if mapped != overrides:
            _write_record(path, {**data, "config_overrides": mapped})


# -- records -----------------------------------------------------------------


def _is_stray_folder(scenario_dir: Path) -> bool:
    """A folder whose name is no scenario id and that holds no scenario record."""
    record = scenario_dir / "scenario.json"
    return (
        scenario_dir.is_dir()
        and not scenario_dir.is_symlink()
        and not is_safe_path_component(scenario_dir.name)
        and not (record.exists() or record.is_symlink())
    )


def _require_kind(path: Path, is_kind: Callable[[Path], bool], label: str) -> None:
    """An entry that exists must be of the expected kind and not a link."""
    if (path.exists() or path.is_symlink()) and (
        path.is_symlink() or not is_kind(path)
    ):
        raise ValueError(f"Archive contains an invalid {label}")


def _check_base_config(path: Path) -> None:
    _require_kind(path, Path.is_file, "base_config.yaml")
    if not path.exists():
        return
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError("Archive contains an unreadable base_config.yaml") from exc
    if not isinstance(config, dict):
        raise ValueError("Archive contains an invalid base_config.yaml")
    try:
        validate_studio_config(read_stored_hazard_numbers(config))
    except ValueError as exc:
        raise ValueError(
            f"Archive contains an invalid base_config.yaml: {exc}"
        ) from exc


def _repair_workspace_json(
    path: Path, workspace_id: str, name: str, warnings: list[str]
) -> None:
    _require_kind(path, Path.is_file, "workspace.json")
    data = _read_record(path, "workspace.json") if path.exists() else {}
    now = _now()
    data["id"] = workspace_id
    data["name"] = name
    data["updated_at"] = now
    data["created_at"] = _utc_iso(data.get("created_at"), now)
    if data.get("lifecycle") not in ("active", "archived"):
        data["lifecycle"] = "active"
    # Counts are rebuilt from the scenarios on first listing.
    data.pop("navigation", None)
    _validate(data, "workspace.json", warnings, _workspace_candidate)
    _write_record(path, data)


def _repair_scenario_json(
    scenario_dir: Path, workspace_id: str, warnings: list[str]
) -> None:
    label = f"scenarios/{scenario_dir.name}/scenario.json"
    if scenario_dir.is_symlink() or not is_safe_path_component(scenario_dir.name):
        raise ValueError(f"Archive contains an invalid scenario folder: {label}")
    path = scenario_dir / "scenario.json"
    _require_kind(path, Path.is_file, label)
    if not path.exists():
        return
    data = _read_record(path, label)
    # The folders are the truth for both ids.
    data["id"] = scenario_dir.name
    data["workspace_id"] = workspace_id
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        data["name"] = scenario_dir.name
    data["created_at"] = _utc_iso(data.get("created_at"), _now())
    data["last_run_at"] = _utc_iso(data.get("last_run_at"), None)
    for field in _RUN_ID_FIELDS:
        if data.get(field) is not None and not is_safe_path_component(data[field]):
            data[field] = None
    status = data.get("status")
    if status not in _SCENARIO_STATUSES:
        data["status"] = "not_run"
    elif status in _INTERRUPTED_STATUSES:
        data["status"] = "failed"  # no run of this machine is behind it
    _validate(data, label, warnings, _scenario_candidate)
    _write_record(path, data)


def _workspace_candidate(data: dict[str, Any]) -> BaseModel:
    """The workspace as ``WorkspaceStorage`` builds it (config checked apart)."""
    return Workspace.model_validate(
        {
            **{key: data.get(key) for key in ("id", "name", "description")},
            **{key: data.get(key) for key in ("lifecycle", "created_at", "updated_at")},
            "base_config": {},
            "storage_path": "",
        }
    )


def _scenario_candidate(data: dict[str, Any]) -> BaseModel:
    """The scenario as ``WorkspaceStorage`` builds it from its record."""
    overrides = data.get("config_overrides", {})
    if isinstance(overrides, dict):
        overrides = read_stored_hazard_numbers(overrides)
    return Scenario.model_validate(
        {
            **{key: data.get(key) for key in ("id", "workspace_id", "name")},
            "description": data.get("description"),
            "config_overrides": overrides,
            "provenance": data.get("provenance"),
            "models_current_plan": bool(data.get("models_current_plan", False)),
            "status": data["status"],
            "created_at": data["created_at"],
            "last_run_at": data["last_run_at"],
            "last_run_id": data.get("last_run_id"),
            "results_summary": data.get("results_summary"),
        }
    )


def _validate(
    data: dict[str, Any],
    label: str,
    warnings: list[str],
    build: Callable[[dict[str, Any]], BaseModel],
) -> None:
    """Reset optional fields the model rejects; refuse anything else."""
    try:
        build(data)
        return
    except ValidationError as exc:
        failed = {str(error["loc"][0]) for error in exc.errors() if error["loc"]}
        if not failed or not failed <= _CLEARABLE_FIELDS.keys():
            raise ValueError(f"Archive contains an invalid {label}") from exc
    for field in sorted(failed):
        data[field] = _CLEARABLE_FIELDS[field]()
        warnings.append(f"Reset an unreadable {field} in {label}")
    try:
        build(data)
    except ValidationError as exc:
        raise ValueError(f"Archive contains an invalid {label}") from exc


def _read_record(path: Path, label: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Archive contains an unreadable {label}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Archive contains an invalid {label}")
    return data


def _write_record(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _utc_iso(value: object, default: Optional[str]) -> Optional[str]:
    """``value`` as a timezone-aware UTC timestamp; naive ones are read as UTC."""
    if not isinstance(value, str):
        return default
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return default
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# -- jobs --------------------------------------------------------------------


def _job_kinds(workspace_id: str, destination: Path) -> tuple[_JobKind, ...]:
    return (
        _JobKind(
            fit_store.JOBS_DIRNAME,
            fit_store.JOB_FILENAME,
            fit_store.WORK_DIRNAME,
            lambda job_dir: _fit_job(job_dir, workspace_id),
        ),
        _JobKind(
            ensemble_store.JOBS_DIRNAME,
            ensemble_store.JOB_FILENAME,
            ensemble_store.WORK_DIRNAME,
            lambda job_dir: _ensemble_job(job_dir, workspace_id, destination),
        ),
    )


def _keep_finished_jobs(jobs_root: Path, kind: _JobKind) -> int:
    """Keep finished jobs (re-homed by ``kind.adopt``); drop every other entry."""
    if not jobs_root.is_dir():
        return 0
    dropped = 0
    for job_dir in sorted(jobs_root.iterdir()):
        usable = job_dir.is_dir() and not job_dir.is_symlink()
        job = kind.adopt(job_dir) if usable else None
        if job is None:
            _remove(job_dir)
            dropped += 1
            continue
        _remove(job_dir / kind.work_dirname)
        for runtime_file in RUNTIME_FILES:
            _remove(job_dir / runtime_file)
        payload = job.model_dump(mode="json", exclude={"result"})
        (job_dir / kind.filename).write_text(
            json.dumps(payload, indent=2), encoding="utf-8"
        )
    return dropped


def _fit_job(job_dir: Path, workspace_id: str) -> Optional[ParamFitJob]:
    job = _load(job_dir / fit_store.JOB_FILENAME, ParamFitJob)
    if job is None or job.status not in FIT_TERMINAL:
        return None
    if job.job_id != job_dir.name or not is_safe_path_component(job.job_id):
        return None
    if not is_safe_path_component(job.inputs.base_scenario_id):
        return None
    return job.model_copy(update={"workspace_id": workspace_id})


def _ensemble_job(
    job_dir: Path, workspace_id: str, destination: Path
) -> Optional[EnsembleJob]:
    job = _load(job_dir / ensemble_store.JOB_FILENAME, EnsembleJob)
    if job is None or job.status not in ENSEMBLE_TERMINAL:
        return None
    if job.job_id != job_dir.name or not ensemble_store.is_job_id(job.job_id):
        return None
    update: dict[str, Any] = {"workspace_id": workspace_id}
    archived = job_dir / ensemble_store.ENSEMBLE_DB_FILENAME
    if job.output is not None and archived.is_file() and not archived.is_symlink():
        database = (
            destination / ensemble_store.JOBS_DIRNAME / job.job_id / archived.name
        )
        update["output"] = job.output.model_copy(
            update={"database_path": str(database.resolve())}
        )
    else:
        update["output"] = None
    return job.model_copy(update=update)


def _load(path: Path, model: type[_Record]) -> Optional[_Record]:
    try:
        return model.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError):
        logger.warning("Dropping unreadable imported job record in %s", path.parent)
        return None


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
