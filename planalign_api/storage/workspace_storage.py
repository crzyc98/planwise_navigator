"""Filesystem storage operations for workspaces and scenarios."""

import json
import logging
import shutil
import uuid
from collections.abc import Hashable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Tuple

import yaml  # type: ignore[import]  # types-PyYAML not in CI deps

from planalign_core.constants import DATABASE_FILENAME, STATUS_RUNNING

from ..config import get_settings
from ..models.workspace import (
    Workspace,
    WorkspaceCreate,
    WorkspaceLifecycle,
    WorkspaceSummary,
)
from ..models.scenario import Scenario, ScenarioCreate
from ..services.path_guard import (
    is_safe_path_component,
    require_safe_path_component,
    require_unlinked_folder,
    resolve_child_path,
)
from ..services.seed_config_validator import read_stored_hazard_numbers
from ..services.storage_usage import directory_bytes, iter_workspace_dirs
from ..services.workspace_files import (
    duckdb_spill_directory,
    iter_workspace_files,
)

if TYPE_CHECKING:
    from ..services.current_result import ResolvedScenarioReadContext

logger = logging.getLogger(__name__)


_TEMPLATE_TO_FORMULA = {
    "simple": "simple_match",
    "tiered": "tiered_match",
    "stretch": "stretch_match",
    "safe_harbor": "safe_harbor_basic",
    "qaca": "qaca_safe_harbor",
}

_MIRRORED_ELIGIBILITY_KEYS: tuple[tuple[str, str, str], ...] = (
    ("employer_core_contribution", "hired_on_or_after", "core_hired_on_or_after"),
    ("employer_match", "hired_on_or_after", "match_hired_on_or_after"),
    (
        "employer_core_contribution",
        "waiting_period_months",
        "core_waiting_period_months",
    ),
    ("employer_match", "waiting_period_months", "match_waiting_period_months"),
    ("employer_core_contribution", "minimum_age", "core_minimum_age"),
    ("employer_match", "minimum_age", "match_minimum_age"),
    (
        "employer_core_contribution",
        "entry_hours_threshold",
        "core_entry_hours_threshold",
    ),
    ("employer_match", "entry_hours_threshold", "match_entry_hours_threshold"),
    ("employer_core_contribution", "entry_hours_period", "core_entry_hours_period"),
    ("employer_match", "entry_hours_period", "match_entry_hours_period"),
    ("employer_core_contribution", "entry_date_frequency", "core_entry_date_frequency"),
    ("employer_match", "entry_date_frequency", "match_entry_date_frequency"),
    (
        "employer_core_contribution",
        "prorate_comp_from_entry_date",
        "core_prorate_comp_from_entry_date",
    ),
    (
        "employer_match",
        "prorate_comp_from_entry_date",
        "match_prorate_comp_from_entry_date",
    ),
)


def _delete_database_files(directory: Path) -> bool:
    """Delete the database, its WAL and its DuckDB spill folder in ``directory``.

    The spill folder is removed only when it is a real folder, never through a
    symlink. Returns whether anything was deleted.
    """
    database = directory / DATABASE_FILENAME
    deleted = False
    for db_file in (database, directory / f"{DATABASE_FILENAME}.wal"):
        if db_file.exists():
            db_file.unlink()
            deleted = True
    spill = duckdb_spill_directory(database)
    if spill.is_dir() and not spill.is_symlink():
        # Scratch data: a file DuckDB removes or still holds must not fail the
        # delete after the database itself is gone.
        shutil.rmtree(spill, ignore_errors=True)
        deleted = True
    return deleted


class WorkspaceStorage:
    """Handles filesystem operations for workspaces and scenarios."""

    def __init__(self, workspaces_root: Optional[Path] = None):
        """Initialize storage with workspace root directory."""
        self.workspaces_root = workspaces_root or get_settings().workspaces_root
        self.workspaces_root.mkdir(parents=True, exist_ok=True)

    def _workspace_path(self, workspace_id: str) -> Path:
        """Get path to workspace directory."""
        return resolve_child_path(
            self.workspaces_root, workspace_id, label="workspace_id"
        )

    def _workspace_json_path(self, workspace_id: str) -> Path:
        """Get path to workspace.json file."""
        return self._workspace_path(workspace_id) / "workspace.json"

    def _base_config_path(self, workspace_id: str) -> Path:
        """Get path to base_config.yaml file."""
        return self._workspace_path(workspace_id) / "base_config.yaml"

    def _scenarios_path(self, workspace_id: str) -> Path:
        """Get path to scenarios directory."""
        return self._workspace_path(workspace_id) / "scenarios"

    def _scenario_path(self, workspace_id: str, scenario_id: str) -> Path:
        """Get path to scenario directory."""
        return resolve_child_path(
            self._scenarios_path(workspace_id), scenario_id, label="scenario_id"
        )

    def _scenario_json_path(self, workspace_id: str, scenario_id: str) -> Path:
        """Get path to scenario.json file."""
        return self._scenario_path(workspace_id, scenario_id) / "scenario.json"

    # ==================== Workspace Operations ====================

    def _rebuild_workspace_navigation_metadata(
        self, workspace_dir: Path, data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Backfill cheap navigation metadata for a legacy workspace."""
        scenario_count = 0
        last_run_at: Optional[datetime] = None
        scenarios_dir = workspace_dir / "scenarios"
        if scenarios_dir.exists():
            for scenario_dir in scenarios_dir.iterdir():
                if not scenario_dir.is_dir():
                    continue
                scenario_count += 1
                scenario_json = scenario_dir / "scenario.json"
                if not scenario_json.exists():
                    continue
                with open(scenario_json) as file:
                    scenario_data = json.load(file)
                if scenario_data.get("last_run_at"):
                    run_at = datetime.fromisoformat(scenario_data["last_run_at"])
                    if last_run_at is None or run_at > last_run_at:
                        last_run_at = run_at

        data["navigation"] = {
            "scenario_count": scenario_count,
            "last_run_at": last_run_at.isoformat() if last_run_at else None,
        }
        with open(workspace_dir / "workspace.json", "w") as file:
            json.dump(data, file, indent=2)
        return data

    def _workspace_navigation_data(
        self, workspace_dir: Path
    ) -> Optional[Dict[str, Any]]:
        workspace_json = workspace_dir / "workspace.json"
        if not workspace_json.exists():
            return None
        with open(workspace_json) as file:
            data = json.load(file)
        navigation = data.get("navigation")
        if not isinstance(navigation, dict) or "scenario_count" not in navigation:
            data = self._rebuild_workspace_navigation_metadata(workspace_dir, data)
        return data

    def _refresh_workspace_navigation_metadata(self, workspace_id: str) -> None:
        workspace_dir = self._workspace_path(workspace_id)
        data = self._workspace_navigation_data(workspace_dir)
        if data is not None:
            self._rebuild_workspace_navigation_metadata(workspace_dir, data)

    def list_workspaces(self) -> List[WorkspaceSummary]:
        """List all workspaces with summary info.

        A workspace whose ``workspace.json`` cannot be read is logged and
        skipped, so one damaged folder never hides every other workspace.
        """
        summaries: List[WorkspaceSummary] = []

        for workspace_dir in sorted(self.workspaces_root.iterdir()):
            if not workspace_dir.is_dir() or workspace_dir.name.startswith("."):
                continue
            try:
                summary = self._workspace_summary(workspace_dir)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logger.warning(
                    "Skipping unreadable workspace %s",
                    workspace_dir.name,
                    exc_info=True,
                )
                continue
            if summary is not None:
                summaries.append(summary)

        return sorted(
            summaries, key=lambda summary: (summary.name.casefold(), summary.id)
        )

    def _workspace_summary(self, workspace_dir: Path) -> Optional[WorkspaceSummary]:
        if workspace_dir.is_symlink() or not is_safe_path_component(workspace_dir.name):
            logger.warning("Skipping workspace folder %s", workspace_dir.name)
            return None
        data = self._workspace_navigation_data(workspace_dir)
        if data is None:
            return None
        if data.get("id") != workspace_dir.name:
            logger.warning(
                "Skipping workspace %s: its record names another workspace",
                workspace_dir.name,
            )
            return None
        navigation = data["navigation"]
        last_run_at = (
            datetime.fromisoformat(navigation["last_run_at"])
            if navigation.get("last_run_at")
            else None
        )

        # Storage size comes from the shared TTL cache and is never scanned
        # here: listing workspaces is on the navigation path, and a workspace
        # tree is large enough that walking it dominates the request.
        # /api/system/status performs the scan.
        cached_bytes = directory_bytes(workspace_dir, allow_scan=False)
        storage_mb = cached_bytes / (1024 * 1024) if cached_bytes is not None else None

        return WorkspaceSummary(
            id=workspace_dir.name,
            name=data["name"],
            description=data.get("description"),
            lifecycle=data.get("lifecycle", "active"),
            created_at=datetime.fromisoformat(data["created_at"]),
            updated_at=datetime.fromisoformat(data["updated_at"]),
            scenario_count=navigation["scenario_count"],
            last_run_at=last_run_at,
            storage_used_mb=storage_mb,
        )

    def search_workspaces(
        self,
        *,
        query: Optional[str] = None,
        lifecycle: Literal["active", "archived", "all"] = "all",
        limit: int = 100,
        offset: int = 0,
        sort: Literal["name", "updated", "last_activity"] = "name",
    ) -> Tuple[List[WorkspaceSummary], int]:
        """Search and page indexed workspace summaries."""
        summaries = self.list_workspaces()
        if lifecycle != "all":
            summaries = [item for item in summaries if item.lifecycle == lifecycle]
        normalized_query = (query or "").strip().casefold()
        if normalized_query:
            summaries = [
                item
                for item in summaries
                if normalized_query in item.name.casefold()
                or normalized_query in (item.description or "").casefold()
            ]

        if sort == "updated":
            summaries.sort(
                key=lambda item: (_as_utc(item.updated_at), item.id), reverse=True
            )
        elif sort == "last_activity":
            summaries.sort(
                key=lambda item: (
                    _as_utc(item.last_run_at or item.updated_at),
                    item.id,
                ),
                reverse=True,
            )
        else:
            summaries.sort(key=lambda item: (item.name.casefold(), item.id))

        total = len(summaries)
        return summaries[offset : offset + limit], total

    def find_workspace_id_for_scenario(self, scenario_id: str) -> Optional[str]:
        """Find which workspace owns a scenario, by ID.

        Routes under /api/scenarios/{scenario_id} and the response-header
        middleware both need this mapping. Deriving it from list_workspaces()
        is orders of magnitude more expensive than it needs to be, because
        that builds full summaries; this only probes for scenario.json.
        """
        require_safe_path_component(scenario_id, label="scenario_id")
        for workspace_dir in iter_workspace_dirs(self.workspaces_root):
            if (workspace_dir / "scenarios" / scenario_id / "scenario.json").exists():
                return workspace_dir.name
        return None

    def find_workspace_id(self, workspace_id: str) -> Optional[str]:
        """Return the name of the workspace folder matching an id, if there is one.

        The result comes from the directory listing, so paths built from it
        never contain the caller's text.
        """
        for workspace_dir in iter_workspace_dirs(self.workspaces_root):
            if workspace_dir.name == workspace_id:
                return workspace_dir.name
        return None

    def get_workspace(self, workspace_id: str) -> Optional[Workspace]:
        """Get a workspace by ID."""
        workspace_json = self._workspace_json_path(workspace_id)
        if not workspace_json.exists():
            return None

        with open(workspace_json) as f:
            data = json.load(f)
        if data.get("id") != workspace_id:
            logger.warning(
                "Ignoring workspace %s: its record names another workspace",
                workspace_id,
            )
            return None

        # Load base config
        base_config_path = self._base_config_path(workspace_id)
        if base_config_path.exists():
            with open(base_config_path) as f:
                base_config = yaml.safe_load(f)
        else:
            base_config = data.get("base_config", {})
        if isinstance(base_config, dict):
            base_config = read_stored_hazard_numbers(base_config)

        return Workspace(
            id=workspace_id,
            name=data["name"],
            description=data.get("description"),
            lifecycle=data.get("lifecycle", "active"),
            created_at=datetime.fromisoformat(data["created_at"]),
            updated_at=datetime.fromisoformat(data["updated_at"]),
            base_config=base_config,
            storage_path=str(self._workspace_path(workspace_id)),
        )

    def create_workspace(
        self, create_data: WorkspaceCreate, default_config: Dict[str, Any]
    ) -> Workspace:
        """Create a new workspace."""
        workspace_id = str(uuid.uuid4())
        workspace_path = self._workspace_path(workspace_id)
        workspace_path.mkdir(parents=True)

        # Create scenarios directory
        (workspace_path / "scenarios").mkdir()
        (workspace_path / "comparisons").mkdir()

        now = datetime.now(timezone.utc)
        base_config = create_data.base_config or default_config

        # Save workspace.json
        workspace_data = {
            "id": workspace_id,
            "name": create_data.name,
            "description": create_data.description,
            "lifecycle": "active",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "navigation": {"scenario_count": 0, "last_run_at": None},
        }

        with open(self._workspace_json_path(workspace_id), "w") as f:
            json.dump(workspace_data, f, indent=2)

        # Save base_config.yaml
        with open(self._base_config_path(workspace_id), "w") as f:
            yaml.dump(base_config, f, default_flow_style=False)

        return Workspace(
            id=workspace_id,
            name=create_data.name,
            description=create_data.description,
            lifecycle="active",
            created_at=now,
            updated_at=now,
            base_config=base_config,
            storage_path=str(workspace_path),
        )

    def update_workspace(
        self,
        workspace_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        base_config: Optional[Dict[str, Any]] = None,
        lifecycle: Optional[WorkspaceLifecycle] = None,
    ) -> Optional[Workspace]:
        """Update a workspace."""
        workspace = self.get_workspace(workspace_id)
        if not workspace:
            return None

        now = datetime.now(timezone.utc)

        # Update workspace.json
        workspace_json_path = self._workspace_json_path(workspace_id)
        with open(workspace_json_path) as f:
            data = json.load(f)

        if name is not None:
            data["name"] = name
        if description is not None:
            data["description"] = description
        if lifecycle is not None:
            data["lifecycle"] = lifecycle
        data["updated_at"] = now.isoformat()

        with open(workspace_json_path, "w") as f:
            json.dump(data, f, indent=2)

        # Update base_config.yaml if provided
        if base_config is not None:
            with open(self._base_config_path(workspace_id), "w") as f:
                yaml.dump(base_config, f, default_flow_style=False)

        return self.get_workspace(workspace_id)

    def _resolve_workspace_for_deletion(self, workspace_id: str) -> Path:
        """Validate and contain a workspace deletion target (fail-closed)."""
        from ..services.path_guard import (
            require_canonical_uuid,
            resolve_direct_child,
            verify_marker_identity,
        )

        canonical = require_canonical_uuid(workspace_id, label="workspace_id")
        workspace_path = resolve_direct_child(self.workspaces_root, canonical)
        verify_marker_identity(
            workspace_path / "workspace.json",
            {"id": str(canonical)},
            label="workspace",
        )
        return workspace_path

    def delete_workspace(self, workspace_id: str) -> bool:
        """Delete a workspace and all its contents.

        Raises:
            PathGuardError: The workspace_id is not a canonical UUID.
            ProtectedPathError: The target escapes the workspaces root,
                is a symlink, or fails marker identity verification.
        """
        workspace_path = self._resolve_workspace_for_deletion(workspace_id)

        shutil.rmtree(workspace_path)
        return True

    # ==================== Scenario Operations ====================

    def list_scenarios(self, workspace_id: str) -> List[Scenario]:
        """List all scenarios in a workspace."""
        scenarios: List[Scenario] = []
        scenarios_dir = self._scenarios_path(workspace_id)

        if not scenarios_dir.exists():
            return scenarios

        for scenario_dir in sorted(scenarios_dir.iterdir()):
            if (
                scenario_dir.is_symlink()
                or not scenario_dir.is_dir()
                or not is_safe_path_component(scenario_dir.name)
                or not (scenario_dir / "scenario.json").exists()
            ):
                continue
            scenario = self._scenario_from_folder(workspace_id, scenario_dir)
            if scenario is not None:
                scenarios.append(scenario)

        return scenarios

    def get_scenario(self, workspace_id: str, scenario_id: str) -> Optional[Scenario]:
        """Get a scenario by ID."""
        scenario_json = self._scenario_json_path(workspace_id, scenario_id)
        if not scenario_json.exists():
            return None
        return self._scenario_from_folder(workspace_id, scenario_json.parent)

    def _scenario_from_folder(
        self, workspace_id: str, scenario_dir: Path
    ) -> Optional[Scenario]:
        """Read a scenario whose ids are its folders, never its stored record.

        A record naming another scenario is ignored. One naming another
        workspace (scenarios imported by earlier releases kept the source
        workspace's id) is read as belonging to this workspace; the next save
        writes the corrected id.
        """
        with open(scenario_dir / "scenario.json") as f:
            data = json.load(f)
        if data.get("id") != scenario_dir.name:
            logger.warning(
                "Ignoring scenario %s: its record names another scenario",
                scenario_dir.name,
            )
            return None
        return Scenario(
            id=scenario_dir.name,
            workspace_id=workspace_id,
            name=data["name"],
            description=data.get("description"),
            config_overrides=read_stored_hazard_numbers(
                data.get("config_overrides", {})
            ),
            provenance=data.get("provenance"),
            models_current_plan=bool(data.get("models_current_plan", False)),
            status=data.get("status", "not_run"),
            created_at=datetime.fromisoformat(data["created_at"]),
            last_run_at=(
                datetime.fromisoformat(data["last_run_at"])
                if data.get("last_run_at")
                else None
            ),
            last_run_id=data.get("last_run_id"),
            results_summary=data.get("results_summary"),
        )

    def create_scenario(
        self, workspace_id: str, create_data: ScenarioCreate
    ) -> Optional[Scenario]:
        """Create a new scenario in a workspace."""
        # Verify workspace exists
        if not self._workspace_json_path(workspace_id).exists():
            return None

        scenario_id = str(uuid.uuid4())
        # Refuse a linked scenarios folder before anything is created there.
        scenario_path = require_unlinked_folder(
            self.workspaces_root, self._scenario_path(workspace_id, scenario_id)
        )
        try:
            scenario_path.mkdir(parents=True)

            # Create subdirectories
            (scenario_path / "results").mkdir()
            (scenario_path / "runs").mkdir()

            now = datetime.now(timezone.utc)

            scenario_data = {
                "id": scenario_id,
                "workspace_id": workspace_id,
                "name": create_data.name,
                "description": create_data.description,
                "config_overrides": create_data.config_overrides,
                "provenance": create_data.provenance,
                "status": "not_run",
                "created_at": now.isoformat(),
            }

            with open(self._scenario_json_path(workspace_id, scenario_id), "w") as f:
                json.dump(scenario_data, f, indent=2)

            # Save overrides.yaml for reference
            with open(scenario_path / "overrides.yaml", "w") as f:
                yaml.dump(create_data.config_overrides, f, default_flow_style=False)

            self._refresh_workspace_navigation_metadata(workspace_id)
        except Exception:
            shutil.rmtree(scenario_path, ignore_errors=True)
            raise

        return Scenario(
            id=scenario_id,
            workspace_id=workspace_id,
            name=create_data.name,
            description=create_data.description,
            config_overrides=create_data.config_overrides,
            provenance=create_data.provenance,
            status="not_run",
            created_at=now,
        )

    def update_scenario(
        self,
        workspace_id: str,
        scenario_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        config_overrides: Optional[Dict[str, Any]] = None,
        models_current_plan: Optional[bool] = None,
    ) -> Optional[Scenario]:
        """Update a scenario.

        Marking a scenario as modeling the current plan unmarks every other
        scenario in the workspace, so at most one is marked.
        """
        scenario_json_path = self._scenario_json_path(workspace_id, scenario_id)
        if not scenario_json_path.exists():
            return None

        with open(scenario_json_path) as f:
            data = json.load(f)

        if name is not None:
            data["name"] = name
        if description is not None:
            data["description"] = description
        if config_overrides is not None:
            data["config_overrides"] = config_overrides
            # Update overrides.yaml
            with open(
                self._scenario_path(workspace_id, scenario_id) / "overrides.yaml", "w"
            ) as f:
                yaml.dump(config_overrides, f, default_flow_style=False)
        if models_current_plan is not None:
            data["models_current_plan"] = models_current_plan
            if models_current_plan:
                self._unmark_current_plan(workspace_id, except_id=scenario_id)
        data["workspace_id"] = workspace_id  # the folder is the truth

        with open(scenario_json_path, "w") as f:
            json.dump(data, f, indent=2)

        return self.get_scenario(workspace_id, scenario_id)

    def _unmark_current_plan(self, workspace_id: str, except_id: str) -> None:
        """Clear the current-plan mark on every scenario but ``except_id``."""
        for scenario_json in self._scenarios_path(workspace_id).glob("*/scenario.json"):
            if scenario_json.parent.name == except_id:
                continue
            with open(scenario_json) as f:
                data = json.load(f)
            if data.pop("models_current_plan", False):
                with open(scenario_json, "w") as f:
                    json.dump(data, f, indent=2)

    def update_scenario_status(
        self,
        workspace_id: str,
        scenario_id: str,
        status: str,
        run_id: Optional[str] = None,
        results_summary: Optional[Dict[str, Any]] = None,
    ) -> Optional[Scenario]:
        """Update scenario status after a run."""
        scenario_json_path = self._scenario_json_path(workspace_id, scenario_id)
        if not scenario_json_path.exists():
            return None

        with open(scenario_json_path) as f:
            data = json.load(f)

        data["status"] = status
        if run_id:
            data["last_run_id"] = run_id
            data["last_run_at"] = (
                datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            )
        if results_summary:
            data["results_summary"] = results_summary
        data["workspace_id"] = workspace_id  # the folder is the truth

        with open(scenario_json_path, "w") as f:
            json.dump(data, f, indent=2)

        if run_id:
            self._refresh_workspace_navigation_metadata(workspace_id)

        return self.get_scenario(workspace_id, scenario_id)

    def _resolve_scenario_for_deletion(
        self, workspace_id: str, scenario_id: str
    ) -> Path:
        """Validate and contain a scenario deletion target (fail-closed)."""
        from ..services.path_guard import (
            require_canonical_uuid,
            resolve_direct_child,
            verify_marker_identity,
        )

        canonical_workspace = require_canonical_uuid(workspace_id, label="workspace_id")
        canonical_scenario = require_canonical_uuid(scenario_id, label="scenario_id")
        # Validate the workspace target first. Otherwise a symlinked workspace
        # directory could make the scenario root resolve into an external tree.
        workspace_path = self._resolve_workspace_for_deletion(str(canonical_workspace))
        scenarios_root = require_unlinked_folder(
            workspace_path, workspace_path / "scenarios"
        )
        scenario_path = resolve_direct_child(scenarios_root, canonical_scenario)
        # The workspace marker was verified above and the scenario is its
        # direct child, so the folder fixes the workspace. A stored
        # workspace_id may be stale (scenarios imported by earlier releases).
        verify_marker_identity(
            scenario_path / "scenario.json",
            {"id": str(canonical_scenario)},
            label="scenario",
        )
        return scenario_path

    def delete_scenario(self, workspace_id: str, scenario_id: str) -> bool:
        """Delete a scenario and all its contents.

        Raises:
            PathGuardError: An identifier is not a canonical UUID.
            ProtectedPathError: The target escapes the scenario root,
                is a symlink, or fails marker identity verification.
        """
        scenario_path = self._resolve_scenario_for_deletion(workspace_id, scenario_id)

        shutil.rmtree(scenario_path)
        self._refresh_workspace_navigation_metadata(workspace_id)
        return True

    def delete_scenario_database(self, workspace_id: str, scenario_id: str) -> bool:
        """Delete only the scenario's DuckDB database file(s), keeping config intact."""
        from ..services.path_guard import (
            ProtectedPathError,
            resolve_direct_child,
            verify_marker_identity,
        )

        scenario_path = self._resolve_scenario_for_deletion(workspace_id, scenario_id)

        deleted = _delete_database_files(scenario_path)

        # Explicit all-result deletion invalidates the latest-success pointer first.
        pointer_path = scenario_path / "current_result.json"
        if pointer_path.exists():
            pointer_path.unlink()
            deleted = True

        # Also clean up run databases
        runs_dir = scenario_path / "runs"
        if runs_dir.is_symlink():
            raise ProtectedPathError("Scenario runs directory is a symlink")
        if runs_dir.is_dir():
            for run_dir in runs_dir.iterdir():
                if not run_dir.is_dir() or run_dir.is_symlink():
                    continue
                try:
                    contained_run = resolve_direct_child(runs_dir, run_dir.name)
                    verify_marker_identity(
                        contained_run / "run_metadata.json",
                        {"run_id": contained_run.name},
                        label="run",
                    )
                except ProtectedPathError:
                    # Ignore stray/legacy run entries; never delete through them.
                    continue
                deleted = _delete_database_files(contained_run) or deleted

        return deleted

    def cleanup_old_runs(
        self,
        workspace_id: str,
        scenario_id: str,
        max_runs: int = 3,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Prune old run directories beyond the retention limit.

        Keeps the most recent `max_runs` runs (by started_at in run_metadata.json,
        falling back to directory mtime) and removes the rest. The run behind the
        current-result pointer is always kept.

        Args:
            workspace_id: UUID of the workspace
            scenario_id: UUID of the scenario
            max_runs: Maximum number of runs to retain (0 = unlimited)
            dry_run: Report what would be removed without deleting anything

        Returns:
            Dictionary with removed_count, bytes_freed, removed_runs list.

        Raises:
            ProtectedPathError: A folder from the workspace down to ``runs``
                is a symlink.
        """
        result: Dict[str, Any] = {
            "removed_count": 0,
            "bytes_freed": 0,
            "removed_runs": [],
        }

        if max_runs <= 0:
            return result

        runs_dir = self._scenario_path(workspace_id, scenario_id) / "runs"
        if not runs_dir.exists():
            return result
        # Refuse to prune through a linked workspace, scenarios or runs folder.
        require_unlinked_folder(self.workspaces_root, runs_dir)

        from ..services.current_result import read_current_result

        pointer = read_current_result(self._scenario_path(workspace_id, scenario_id))
        protected_run_id = str(pointer.run_id) if pointer else None

        # Collect run directories with their started_at timestamps
        run_entries: List[Dict[str, Any]] = []
        for run_dir in runs_dir.iterdir():
            if not run_dir.is_dir() or run_dir.is_symlink():
                continue
            run_entries.append(
                {
                    "path": run_dir,
                    "started_at": _run_started_at(run_dir),
                    "run_id": run_dir.name,
                }
            )

        if len(run_entries) <= max_runs:
            return result

        # Sort newest first, prune the tail
        run_entries.sort(key=lambda e: e["started_at"], reverse=True)
        removable = [
            entry for entry in run_entries if entry["run_id"] != protected_run_id
        ]
        keep_other_count = max(max_runs - (1 if protected_run_id else 0), 0)
        to_remove = removable[keep_other_count:]

        for entry in to_remove:
            run_dir = entry["path"]
            run_id = entry["run_id"]
            try:
                dir_size = sum(
                    f.stat().st_size for f in run_dir.rglob("*") if f.is_file()
                )
                if not dry_run:
                    shutil.rmtree(run_dir)
                    freed_mb = dir_size / (1024 * 1024)
                    logger.info(f"Pruned old run {run_id} ({freed_mb:.1f}MB)")
                result["removed_count"] += 1
                result["bytes_freed"] += dir_size
                result["removed_runs"].append(run_id)
            except Exception as e:
                logger.warning(f"Failed to remove run {run_id}: {e}")

        return result

    def get_scenario_database_path(self, workspace_id: str, scenario_id: str) -> Path:
        """Get path to scenario's DuckDB database."""
        return self._scenario_path(workspace_id, scenario_id) / DATABASE_FILENAME

    def allocate_run_directory(
        self, workspace_id: str, scenario_id: str, run_id: str
    ) -> Path:
        """Exclusively allocate a contained managed-run directory.

        Refused when a folder from the workspace down to ``runs`` is a
        symlink, so a run's seeds and dbt folders stay in the workspace.
        """
        from ..services.current_result import allocate_run_directory

        scenario_path = self._scenario_path(workspace_id, scenario_id)
        require_unlinked_folder(self.workspaces_root, scenario_path / "runs")
        return allocate_run_directory(scenario_path, run_id)

    def publish_current_result(
        self, workspace_id: str, scenario_id: str, run_id: str
    ) -> Path:
        """Atomically select a completed managed run and return its database."""
        from ..services.current_result import publish_current_result

        pointer = publish_current_result(
            self._scenario_path(workspace_id, scenario_id), run_id
        )
        assert pointer.database_path is not None
        return pointer.database_path

    def get_scenario_read_context(
        self, workspace_id: str, scenario_id: str
    ) -> "ResolvedScenarioReadContext":
        from ..services.current_result import resolve_scenario_read_context

        return resolve_scenario_read_context(
            self._scenario_path(workspace_id, scenario_id)
        )

    def delete_run(
        self,
        workspace_id: str,
        scenario_id: str,
        run_id: str,
        *,
        allow_current_result: bool = False,
    ) -> bool:
        """Delete one exact run, requiring opt-in when it is currently selected."""
        from ..services.path_guard import (
            PathGuardError,
            ProtectedPathError,
            resolve_direct_child,
            verify_marker_identity,
        )

        try:
            scenario_path = self._scenario_path(workspace_id, scenario_id)
            runs_dir = require_unlinked_folder(
                self.workspaces_root, scenario_path / "runs"
            )
            run_dir = resolve_direct_child(runs_dir, run_id)
            verify_marker_identity(
                run_dir / "run_metadata.json",
                {"run_id": run_dir.name},
                label="run",
            )
        except (PathGuardError, ProtectedPathError):
            return False
        from ..services.current_result import read_current_result

        pointer = read_current_result(scenario_path)
        if pointer and str(pointer.run_id) == run_id:
            if not allow_current_result:
                raise ValueError("run is the current successful result")
            (scenario_path / "current_result.json").unlink()
        shutil.rmtree(run_dir)
        return True

    def get_merged_config(
        self, workspace_id: str, scenario_id: str
    ) -> Optional[Dict[str, Any]]:
        """Get merged configuration (base + overrides) for a scenario."""
        workspace = self.get_workspace(workspace_id)
        scenario = self.get_scenario(workspace_id, scenario_id)

        if not workspace or not scenario:
            return None

        return self._merge_config(workspace, scenario)

    def get_merged_config_for(
        self, workspace: Workspace, scenario_id: str
    ) -> Optional[Dict[str, Any]]:
        """Merge an already-loaded workspace with one of its scenarios.

        Callers that need the merged config for multiple scenarios of the
        same workspace (e.g. a two-scenario diff) can fetch the workspace
        once and reuse it here, instead of re-reading workspace.json/
        base_config.yaml from disk on every call like get_merged_config does.
        """
        scenario = self.get_scenario(workspace.id, scenario_id)
        if not scenario:
            return None
        return self._merge_config(workspace, scenario)

    def merge_overrides(
        self, workspace_id: str, config_overrides: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """The merged config a scenario with ``config_overrides`` would get.

        Lets a caller preview a scenario before creating it (e.g. applying a
        parameter pack, #588) with exactly the merge a real scenario receives.
        """
        workspace = self.get_workspace(workspace_id)
        if workspace is None:
            return None
        draft = Scenario(
            id="preview",
            workspace_id=workspace_id,
            name="preview",
            config_overrides=config_overrides,
            created_at=datetime.now(timezone.utc),
        )
        return self._merge_config(workspace, draft)

    def preview_base_config(
        self, workspace_id: str, base_config: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Resolve a draft workspace with the normal scenario merge, without writes."""
        workspace = self.get_workspace(workspace_id)
        if workspace is None:
            return None
        draft = Scenario(
            id="preview",
            workspace_id=workspace_id,
            name="preview",
            config_overrides={},
            created_at=datetime.now(timezone.utc),
        )
        return self._merge_config(
            workspace.model_copy(update={"base_config": base_config}, deep=True), draft
        )

    def _merge_config(self, workspace: Workspace, scenario: Scenario) -> Dict[str, Any]:
        """Pure merge of a loaded workspace + scenario (no I/O)."""
        # E091: Debug logging for year range tracking
        base_sim = workspace.base_config.get("simulation", {})
        override_sim = scenario.config_overrides.get("simulation", {})
        logger.info(f"E091: Base config simulation: {base_sim}")
        logger.info(f"E091: Override config simulation: {override_sim}")

        # Deep merge base config with overrides
        merged = self._deep_merge(workspace.base_config, scenario.config_overrides)
        logger.info(f"E091: Merged config simulation: {merged.get('simulation', {})}")

        self._reconcile_hire_date_cutoffs(scenario.config_overrides, merged)
        self._reconcile_match_formula(merged)
        self._resolve_deferral_match_response(merged)

        # Ensure employer_match and employer_core_contribution always have defaults
        # This handles workspaces created before these sections were added
        if "employer_match" not in merged:
            merged["employer_match"] = {
                "active_formula": "simple_match",
                "formulas": {
                    "simple_match": {
                        "name": "Simple Match",
                        "type": "simple",
                        "match_rate": 0.50,
                        "max_match_percentage": 0.06,
                    },
                },
            }
        if "employer_core_contribution" not in merged:
            merged["employer_core_contribution"] = {
                "enabled": True,
                "status": "flat",
                "contribution_rate": 0.03,
            }

        # Fall back to global CSV seed files for seed config sections
        self._inject_seed_config_defaults(merged)

        return merged

    @staticmethod
    def _reconcile_hire_date_cutoffs(
        overrides: Dict[str, Any], merged: Dict[str, Any]
    ) -> None:
        """Let a scenario's engine-key hire-date cutoff beat a workspace Studio key (#1426).

        Within one layer ``dc_plan.<benefit>_hired_on_or_after`` wins over
        ``<section>.eligibility.hired_on_or_after``. When a workspace sets the
        Studio key and a scenario sets or clears the engine key without setting
        the Studio key, mirroring the scenario's value onto ``merged["dc_plan"]``
        keeps scenario precedence across ``to_dbt_vars``, archiving and diffs,
        while leaving configs that do not use these keys untouched.
        """
        override_dc = overrides.get("dc_plan")
        for section_key, elig_key, dc_plan_key in _MIRRORED_ELIGIBILITY_KEYS:
            if isinstance(override_dc, dict) and dc_plan_key in override_dc:
                continue
            override_section = overrides.get(section_key)
            override_elig = (
                override_section.get("eligibility")
                if isinstance(override_section, dict)
                else None
            )
            if not (isinstance(override_elig, dict) and elig_key in override_elig):
                continue
            merged_dc = merged.get("dc_plan")
            if isinstance(merged_dc, dict) and dc_plan_key in merged_dc:
                merged_dc = dict(merged_dc)
                merged_dc[dc_plan_key] = override_elig[elig_key]
                merged["dc_plan"] = merged_dc
        # Plan-level entry date: scenario eligibility.entry_date_frequency beats workspace dc_plan key.
        override_plan_elig = overrides.get("eligibility")
        if (
            not (
                isinstance(override_dc, dict)
                and "eligibility_entry_date_frequency" in override_dc
            )
            and isinstance(override_plan_elig, dict)
            and "entry_date_frequency" in override_plan_elig
        ):
            merged_dc = merged.get("dc_plan")
            if (
                isinstance(merged_dc, dict)
                and "eligibility_entry_date_frequency" in merged_dc
            ):
                merged_dc = dict(merged_dc)
                merged_dc["eligibility_entry_date_frequency"] = override_plan_elig[
                    "entry_date_frequency"
                ]
                merged["dc_plan"] = merged_dc

    @staticmethod
    def _reconcile_match_formula(merged: Dict[str, Any]) -> None:
        """Point employer_match.active_formula at dc_plan.match_template.

        The DC Plan UI writes the selected formula to dc_plan.match_template
        (scenario overrides) but never touches employer_match.active_formula
        (workspace base config), leaving a stale "simple_match" label even when
        tiered or other formulas are active. A null or mistyped section is left
        unchanged for config validation to report.
        """
        dc_plan = merged.get("dc_plan")
        template = dc_plan.get("match_template") if isinstance(dc_plan, dict) else None
        employer_match = merged.get("employer_match")
        if (
            template
            and isinstance(template, Hashable)
            and isinstance(employer_match, dict)
        ):
            key: Any = template  # any hashable value, as main looked it up
            employer_match["active_formula"] = _TEMPLATE_TO_FORMULA.get(key, key)

    @staticmethod
    def _resolve_deferral_match_response(merged: Dict[str, Any]) -> None:
        """Normalize Studio and legacy match-response settings for simulation."""
        legacy = merged.get("deferral_match_response", {})
        resolved = dict(legacy) if isinstance(legacy, dict) else {}
        dc_plan = merged.get("dc_plan", {})
        studio = (
            dc_plan.get("deferral_match_response", {})
            if isinstance(dc_plan, dict)
            else {}
        )
        if isinstance(studio, dict):
            resolved.update(studio)
        # Studio exposes this behavior as an enabled-by-default match setting.
        # CLI and non-workspace configuration retain their typed false default.
        resolved.setdefault("enabled", True)
        merged["deferral_match_response"] = resolved

    def _inject_seed_config_defaults(self, merged: Dict[str, Any]) -> None:
        """Inject global CSV seed defaults for missing seed config sections.

        For each of promotion_hazard, age_bands, and tenure_bands:
        if the key is absent from the merged config, read from the
        global dbt/seeds/ CSV files and inject into the config dict.
        """
        from ..services.promotion_hazard_service import PromotionHazardService
        from ..services.band_service import BandService

        try:
            if "promotion_hazard" not in merged:
                ph_service = PromotionHazardService()
                ph_config = ph_service.read_all()
                merged["promotion_hazard"] = {
                    "base_rate": ph_config.base.base_rate,
                    "level_dampener_factor": ph_config.base.level_dampener_factor,
                    "age_multipliers": [
                        {"age_band": m.age_band, "multiplier": m.multiplier}
                        for m in ph_config.age_multipliers
                    ],
                    "tenure_multipliers": [
                        {"tenure_band": m.tenure_band, "multiplier": m.multiplier}
                        for m in ph_config.tenure_multipliers
                    ],
                }
                logger.info("Injected promotion_hazard defaults from global CSV seeds")
        except Exception as e:
            logger.warning(f"Could not read promotion hazard defaults from CSV: {e}")

        try:
            if "age_bands" not in merged or "tenure_bands" not in merged:
                band_service = BandService(workspaces_root=self.workspaces_root)
                band_config = band_service.read_band_configs()

                if "age_bands" not in merged:
                    merged["age_bands"] = [
                        {
                            "band_id": b.band_id,
                            "band_label": b.band_label,
                            "min_value": b.min_value,
                            "max_value": b.max_value,
                            "display_order": b.display_order,
                        }
                        for b in band_config.age_bands
                    ]
                    logger.info("Injected age_bands defaults from global CSV seeds")

                if "tenure_bands" not in merged:
                    merged["tenure_bands"] = [
                        {
                            "band_id": b.band_id,
                            "band_label": b.band_label,
                            "min_value": b.min_value,
                            "max_value": b.max_value,
                            "display_order": b.display_order,
                        }
                        for b in band_config.tenure_bands
                    ]
                    logger.info("Injected tenure_bands defaults from global CSV seeds")
        except Exception as e:
            logger.warning(f"Could not read band defaults from CSV: {e}")

    # Seed config sections that should replace atomically (not deep-merge)
    _ATOMIC_SECTIONS = {"promotion_hazard", "age_bands", "tenure_bands"}

    def _deep_merge(
        self, base: Dict[str, Any], overrides: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Deep merge two dictionaries.

        Seed config sections (promotion_hazard, age_bands, tenure_bands)
        are treated as atomic replacements — the override replaces the
        entire section rather than merging field-by-field.
        """
        result = base.copy()

        for key, value in overrides.items():
            matching_key = key
            if matching_key not in result:
                matching_key = next(
                    (base_key for base_key in result if str(base_key) == str(key)),
                    key,
                )
            if key in self._ATOMIC_SECTIONS:
                # Section-level replacement for seed configs
                result[key] = value
            elif (
                matching_key in result
                and isinstance(result[matching_key], dict)
                and isinstance(value, dict)
            ):
                result[key] = self._deep_merge(result.pop(matching_key), value)
            else:
                if matching_key != key:
                    result.pop(matching_key)
                result[key] = value

        return result

    def update_base_config_key(
        self, workspace_id: str, key_path: str, value: Any
    ) -> bool:
        """
        Update a specific key in the workspace's base_config.yaml.

        Args:
            workspace_id: The workspace ID
            key_path: Dot-separated path to the key (e.g., "setup.census_parquet_path")
            value: The value to set

        Returns:
            True if successful, False if workspace doesn't exist
        """
        base_config_path = self._base_config_path(workspace_id)
        if not base_config_path.exists():
            return False

        # Load existing config
        with open(base_config_path) as f:
            config = yaml.safe_load(f) or {}

        # Navigate to the key and set value
        keys = key_path.split(".")
        current = config
        for key in keys[:-1]:
            if key not in current:
                current[key] = {}
            current = current[key]
        current[keys[-1]] = value

        # Save back to file
        with open(base_config_path, "w") as f:
            yaml.dump(config, f, default_flow_style=False)

        return True

    # ==================== Workspace Repair Operations ====================

    def repair_workspaces(self) -> Dict[str, Any]:
        """
        Scan and repair corrupted workspace and scenario JSON files.

        This method checks all workspaces for corrupted JSON files and attempts
        to repair them by:
        1. Detecting JSON parse errors
        2. Backing up corrupted files
        3. Recreating minimal valid JSON from available metadata

        Returns:
            Dictionary with repair report:
            - workspaces_scanned: Number of workspaces checked
            - scenarios_scanned: Number of scenarios checked
            - repairs: List of repair actions taken
            - errors: List of unrecoverable errors
        """
        report: Dict[str, Any] = {
            "workspaces_scanned": 0,
            "scenarios_scanned": 0,
            "repairs": [],
            "errors": [],
        }

        logger.info("Starting workspace repair scan...")

        for workspace_dir in sorted(self.workspaces_root.iterdir()):
            if not workspace_dir.is_dir() or workspace_dir.name.startswith("."):
                continue

            workspace_id = workspace_dir.name
            report["workspaces_scanned"] += 1

            # Check and repair workspace.json
            workspace_json = workspace_dir / "workspace.json"
            repair_result = self._repair_json_file(
                workspace_json,
                self._create_minimal_workspace_json,
                {"workspace_id": workspace_id, "workspace_dir": workspace_dir},
            )
            if repair_result:
                report["repairs"].append(repair_result)

            # Check and repair scenario files
            scenarios_dir = workspace_dir / "scenarios"
            if scenarios_dir.exists():
                for scenario_dir in scenarios_dir.iterdir():
                    if not scenario_dir.is_dir():
                        continue

                    scenario_id = scenario_dir.name
                    report["scenarios_scanned"] += 1

                    scenario_json = scenario_dir / "scenario.json"
                    repair_result = self._repair_json_file(
                        scenario_json,
                        self._create_minimal_scenario_json,
                        {
                            "workspace_id": workspace_id,
                            "scenario_id": scenario_id,
                            "scenario_dir": scenario_dir,
                        },
                    )
                    if repair_result:
                        report["repairs"].append(repair_result)

        logger.info(
            f"Workspace repair complete: {report['workspaces_scanned']} workspaces, "
            f"{report['scenarios_scanned']} scenarios, {len(report['repairs'])} repairs"
        )

        return report

    def _repair_json_file(
        self,
        json_path: Path,
        create_minimal_fn,
        context: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """
        Attempt to repair a JSON file if corrupted.

        Args:
            json_path: Path to the JSON file
            create_minimal_fn: Function to create minimal valid JSON
            context: Context data for the creation function

        Returns:
            Repair action dict if repaired, None if file was OK or doesn't exist
        """
        if not json_path.exists():
            # File doesn't exist - create it if parent directory exists
            if json_path.parent.exists():
                logger.warning(f"Missing JSON file, creating: {json_path}")
                try:
                    minimal_data = create_minimal_fn(context)
                    with open(json_path, "w") as f:
                        json.dump(minimal_data, f, indent=2)
                    return {
                        "file": str(json_path),
                        "action": "created",
                        "reason": "file_missing",
                    }
                except Exception as e:
                    logger.error(f"Failed to create {json_path}: {e}")
                    return {
                        "file": str(json_path),
                        "action": "failed",
                        "reason": str(e),
                    }
            return None

        # Try to load the JSON file
        try:
            with open(json_path, "r") as f:
                content = f.read()

            # Check for empty file
            if not content.strip():
                raise json.JSONDecodeError("Empty file", content, 0)

            # Try to parse
            data = json.loads(content)

            # Validate required fields exist
            if json_path.name == "workspace.json":
                required = ["id", "name", "created_at", "updated_at"]
            else:  # scenario.json
                required = ["id", "workspace_id", "name", "created_at"]

            missing = [f for f in required if f not in data]
            if missing:
                raise ValueError(f"Missing required fields: {missing}")

            return None  # File is OK

        except (ValueError, UnicodeDecodeError) as e:
            logger.warning(f"Corrupted JSON file detected: {json_path} - {e}")

            # Backup the corrupted file
            backup_path = json_path.with_suffix(".json.corrupted")
            backup_num = 1
            while backup_path.exists():
                backup_path = json_path.with_suffix(f".json.corrupted.{backup_num}")
                backup_num += 1

            try:
                shutil.copy2(json_path, backup_path)
                logger.info(f"Backed up corrupted file to: {backup_path}")
            except Exception as backup_err:
                logger.error(f"Failed to backup corrupted file: {backup_err}")

            # Try to salvage partial data
            salvaged_data = self._try_salvage_json(json_path)

            # Create minimal valid JSON
            try:
                minimal_data = create_minimal_fn(context, salvaged_data)
                with open(json_path, "w") as f:
                    json.dump(minimal_data, f, indent=2)

                return {
                    "file": str(json_path),
                    "action": "repaired",
                    "reason": str(e),
                    "backup": str(backup_path),
                    "salvaged_fields": (
                        list(salvaged_data.keys()) if salvaged_data else []
                    ),
                }
            except Exception as repair_err:
                logger.error(f"Failed to repair {json_path}: {repair_err}")
                return {
                    "file": str(json_path),
                    "action": "failed",
                    "reason": str(repair_err),
                }

    def _try_salvage_json(self, json_path: Path) -> Dict[str, Any]:
        """
        Try to salvage partial data from a corrupted JSON file.

        Uses multiple strategies:
        1. Try parsing with error recovery
        2. Extract key-value pairs with regex
        3. Return empty dict if nothing salvageable
        """
        salvaged = {}

        try:
            with open(json_path, "r", errors="replace") as f:
                content = f.read()

            # Try to find common field patterns
            import re

            # Look for "id": "value" patterns
            id_match = re.search(r'"id"\s*:\s*"([^"]+)"', content)
            if id_match:
                salvaged["id"] = id_match.group(1)

            # Look for "name": "value" patterns
            name_match = re.search(r'"name"\s*:\s*"([^"]+)"', content)
            if name_match:
                salvaged["name"] = name_match.group(1)

            # Look for "workspace_id": "value" patterns
            ws_id_match = re.search(r'"workspace_id"\s*:\s*"([^"]+)"', content)
            if ws_id_match:
                salvaged["workspace_id"] = ws_id_match.group(1)

            # Look for "description": "value" patterns
            desc_match = re.search(r'"description"\s*:\s*"([^"]*)"', content)
            if desc_match:
                salvaged["description"] = desc_match.group(1)

            # Look for ISO date patterns for created_at/updated_at
            date_pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
            dates = re.findall(date_pattern, content)
            if dates:
                salvaged["_salvaged_dates"] = dates

        except Exception as e:
            logger.debug(f"Could not salvage data from {json_path}: {e}")

        return salvaged

    def _create_minimal_workspace_json(
        self, context: Dict[str, Any], salvaged: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Create minimal valid workspace.json from context and salvaged data."""
        salvaged = salvaged or {}
        now = datetime.now(timezone.utc).isoformat()

        # Try to use salvaged dates
        dates = salvaged.get("_salvaged_dates", [])
        created_at = dates[0] if dates else now
        updated_at = dates[-1] if dates else now

        return {
            "id": context["workspace_id"],
            "name": salvaged.get(
                "name", f"Recovered Workspace ({context['workspace_id'][:8]})"
            ),
            "description": salvaged.get(
                "description", "Workspace recovered from corrupted data"
            ),
            "created_at": created_at,
            "updated_at": updated_at,
        }

    def _create_minimal_scenario_json(
        self, context: Dict[str, Any], salvaged: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Create minimal valid scenario.json from context and salvaged data."""
        salvaged = salvaged or {}
        now = datetime.now(timezone.utc).isoformat()

        # Try to use salvaged dates
        dates = salvaged.get("_salvaged_dates", [])
        created_at = dates[0] if dates else now

        return {
            "id": context["scenario_id"],
            "workspace_id": context["workspace_id"],
            "name": salvaged.get(
                "name", f"Recovered Scenario ({context['scenario_id'][:8]})"
            ),
            "description": salvaged.get(
                "description", "Scenario recovered from corrupted data"
            ),
            "config_overrides": {},
            "status": "not_run",
            "created_at": created_at,
        }

    # ==================== Export Operations ====================

    def get_workspace_files_for_export(self, workspace_id: str) -> List[Path]:
        """Get list of all files in a workspace for export.

        Args:
            workspace_id: UUID of the workspace

        Returns:
            The workspace's regular files as ``iter_workspace_files`` walks
            them: no symbolic links, nothing outside the workspace, and no
            DuckDB spill or run ``dbt_project`` folders

        Raises:
            ValueError: If workspace does not exist
        """
        workspace_path = self._workspace_path(workspace_id)
        if not workspace_path.exists():
            raise ValueError(f"Workspace not found: {workspace_id}")

        return list(iter_workspace_files(workspace_path))

    def is_simulation_running(self, workspace_id: str) -> bool:
        """Check if any simulation is currently running for a workspace.

        This checks for running scenarios by looking at scenario status fields.

        Args:
            workspace_id: UUID of the workspace

        Returns:
            True if any scenario has a 'running' status, False otherwise
        """
        scenarios_dir = self._scenarios_path(workspace_id)
        if not scenarios_dir.exists():
            return False

        for scenario_dir in scenarios_dir.iterdir():
            if not scenario_dir.is_dir():
                continue

            scenario_json = scenario_dir / "scenario.json"
            if not scenario_json.exists():
                continue

            try:
                with open(scenario_json) as f:
                    data = json.load(f)
                if data.get("status") == STATUS_RUNNING:
                    return True
            except (json.JSONDecodeError, IOError):
                continue

        return False


def _run_started_at(run_dir: Path) -> datetime:
    """Return a run's start time as an aware datetime for retention ordering.

    Archived runs record a naive local ``started_at``; runs without readable
    metadata (in progress, or corrupt) fall back to directory mtime so a live
    run is never ranked oldest and pruned out from under itself.
    """
    try:
        with open(run_dir / "run_metadata.json") as f:
            started_at = datetime.fromisoformat(json.load(f)["started_at"])
        return started_at if started_at.tzinfo else started_at.astimezone()
    except (OSError, ValueError, KeyError, TypeError):
        return datetime.fromtimestamp(run_dir.stat().st_mtime, tz=timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Compare naive (legacy) and aware timestamps; naive ones are read as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
