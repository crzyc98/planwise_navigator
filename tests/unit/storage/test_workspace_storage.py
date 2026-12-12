"""Tests for WorkspaceStorage: repair, cleanup, running check, deep merge, and seed injection."""

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest
import duckdb
import uuid

from planalign_api.services.path_guard import PathGuardError, ProtectedPathError
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_api.models.scenario import Scenario
from planalign_api.models.workspace import Workspace
from planalign_orchestrator.config import SimulationConfig, load_simulation_config
from planalign_orchestrator.config.export import to_dbt_vars

# --- Helpers ---


def _make_workspace(tmp_path: Path, workspace_id: str = "ws-1") -> Path:
    """Create a minimal workspace directory structure."""
    ws_dir = tmp_path / workspace_id
    ws_dir.mkdir()
    (ws_dir / "workspace.json").write_text(
        json.dumps(
            {
                "id": workspace_id,
                "name": "Test",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    )
    (ws_dir / "scenarios").mkdir()
    return ws_dir


def _make_scenario(ws_dir: Path, scenario_id: str = "sc-1") -> Path:
    """Create a minimal scenario directory."""
    sc_dir = ws_dir / "scenarios" / scenario_id
    sc_dir.mkdir(parents=True)
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "id": scenario_id,
                "workspace_id": ws_dir.name,
                "name": "Test Scenario",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    )
    (sc_dir / "runs").mkdir()
    return sc_dir


def _workspace_config(base_config: Dict[str, Any]) -> Workspace:
    """Build an in-memory workspace for pure merge tests."""
    now = datetime.now(timezone.utc)
    return Workspace(
        id="workspace-match-response",
        name="Match response workspace",
        created_at=now,
        updated_at=now,
        base_config=base_config,
        storage_path="/tmp/workspace-match-response",
    )


def _scenario_config(overrides: Dict[str, Any]) -> Scenario:
    """Build an in-memory Studio scenario for pure merge tests."""
    return Scenario(
        id="scenario-match-response",
        workspace_id="workspace-match-response",
        name="Match response scenario",
        config_overrides=overrides,
        created_at=datetime.now(timezone.utc),
    )


def _make_run(
    sc_dir: Path,
    run_id: str,
    started_at: datetime,
    file_size_bytes: int = 1024,
) -> Path:
    """Create a run directory with metadata and a dummy file."""
    run_dir = sc_dir / "runs" / run_id
    run_dir.mkdir(parents=True)
    metadata = {
        "run_id": run_id,
        "started_at": started_at.isoformat(),
        "status": "completed",
    }
    (run_dir / "run_metadata.json").write_text(json.dumps(metadata, indent=2))
    (run_dir / "simulation.duckdb").write_bytes(b"\x00" * file_size_bytes)
    return run_dir


@pytest.mark.fast
class TestWorkspaceLifecycle:
    """Archive state is persisted, reversible, and backward compatible."""

    def test_existing_workspace_defaults_to_active(self, storage, tmp_path):
        _make_workspace(tmp_path)

        workspace = storage.get_workspace("ws-1")
        summary = storage.list_workspaces()[0]

        assert workspace is not None
        assert workspace.lifecycle == "active"
        assert summary.lifecycle == "active"

    def test_archive_and_restore_only_update_workspace_metadata(
        self, storage, tmp_path
    ):
        workspace_dir = _make_workspace(tmp_path)
        scenario_dir = _make_scenario(workspace_dir)

        archived = storage.update_workspace("ws-1", lifecycle="archived")

        assert archived is not None
        assert archived.lifecycle == "archived"
        assert scenario_dir.exists()
        metadata = json.loads((workspace_dir / "workspace.json").read_text())
        assert metadata["lifecycle"] == "archived"

        restored = storage.update_workspace("ws-1", lifecycle="active")

        assert restored is not None
        assert restored.lifecycle == "active"
        assert scenario_dir.exists()

    def test_navigation_listing_does_not_reopen_scenario_tree_after_backfill(
        self, storage, tmp_path, monkeypatch
    ):
        workspace_dir = _make_workspace(tmp_path)
        _make_scenario(workspace_dir)
        assert storage.list_workspaces()[0].scenario_count == 1

        original_iterdir = Path.iterdir

        def reject_scenario_walk(path: Path):
            if path.name == "scenarios":
                raise AssertionError("navigation listing walked the scenario tree")
            return original_iterdir(path)

        monkeypatch.setattr(Path, "iterdir", reject_scenario_walk)

        assert storage.list_workspaces()[0].scenario_count == 1

    def test_search_workspaces_filters_sorts_and_pages(self, storage, tmp_path):
        for workspace_id, name, lifecycle in (
            ("ws-1", "Zulu Client", "active"),
            ("ws-2", "Alpha Client", "active"),
            ("ws-3", "Archived Alpha", "archived"),
        ):
            workspace_dir = _make_workspace(tmp_path, workspace_id)
            metadata_path = workspace_dir / "workspace.json"
            metadata = json.loads(metadata_path.read_text())
            metadata.update(
                name=name,
                description="Retirement advisory",
                lifecycle=lifecycle,
            )
            metadata_path.write_text(json.dumps(metadata))

        page, total = storage.search_workspaces(
            query="client", lifecycle="active", limit=1, offset=0, sort="name"
        )

        assert total == 2
        assert [workspace.name for workspace in page] == ["Alpha Client"]


def _simulation_base_config() -> Dict[str, Any]:
    """Return a complete configuration shape suitable for typed merge checks."""
    return load_simulation_config("config/simulation_config.yaml").model_dump(
        mode="json"
    )


@pytest.fixture
def storage(tmp_path: Path) -> WorkspaceStorage:
    return WorkspaceStorage(workspaces_root=tmp_path)


@pytest.mark.fast
class TestMatchResponseResolution:
    """Contract coverage for Studio-to-simulation match-response resolution."""

    @pytest.fixture(autouse=True)
    def disable_seed_injection(self, storage, monkeypatch):
        monkeypatch.setattr(
            storage, "_inject_seed_config_defaults", lambda merged: None
        )

    def test_dc_plan_settings_resolve_to_enabled_top_level_block(self, storage):
        base_config = _simulation_base_config()
        base_config.pop("deferral_match_response", None)
        merged = storage._merge_config(
            _workspace_config(base_config),
            _scenario_config(
                {"dc_plan": {"deferral_match_response": {"enabled": True}}}
            ),
        )

        assert merged["deferral_match_response"]["enabled"] is True
        assert SimulationConfig.model_validate(merged).deferral_match_response.enabled

    def test_legacy_top_level_settings_remain_supported(self, storage):
        base_config = _simulation_base_config()
        base_config.pop("deferral_match_response", None)
        merged = storage._merge_config(
            _workspace_config(base_config),
            _scenario_config({"deferral_match_response": {"enabled": True}}),
        )

        assert merged["deferral_match_response"]["enabled"] is True

    def test_dc_plan_settings_override_legacy_settings(self, storage):
        merged = storage._merge_config(
            _workspace_config(
                {
                    **_simulation_base_config(),
                    "deferral_match_response": {
                        "enabled": True,
                        "upward_participation_rate": 0.25,
                    },
                }
            ),
            _scenario_config(
                {
                    "dc_plan": {
                        "deferral_match_response": {
                            "enabled": False,
                            "upward_participation_rate": 0.40,
                            "downward_enabled": True,
                            "downward_participation_rate": 0.05,
                        }
                    }
                }
            ),
        )

        assert merged["deferral_match_response"] == {
            "enabled": False,
            "upward_participation_rate": 0.40,
            "downward_enabled": True,
            "downward_participation_rate": 0.05,
        }

    def test_absent_block_resolves_to_explicit_studio_enabled_default(self, storage):
        base_config = _simulation_base_config()
        base_config.pop("deferral_match_response", None)
        merged = storage._merge_config(
            _workspace_config(base_config), _scenario_config({})
        )

        assert merged["deferral_match_response"] == {"enabled": True}
        assert SimulationConfig.model_validate(merged).deferral_match_response.enabled

    def test_resolved_settings_export_the_flag_and_match_ceiling(self, storage):
        base_config = _simulation_base_config()
        base_config.pop("deferral_match_response", None)
        merged = storage._merge_config(
            _workspace_config(base_config),
            _scenario_config(
                {"dc_plan": {"deferral_match_response": {"enabled": True}}}
            ),
        )

        dbt_vars = to_dbt_vars(SimulationConfig.model_validate(merged))

        assert dbt_vars["deferral_match_response_enabled"] is True
        assert dbt_vars["employer_match_max_deferral_rate"] > 0


# ==================== repair_workspaces ====================


@pytest.mark.fast
class TestRepairWorkspaces:
    """Tests for the repair_workspaces method."""

    def test_no_workspaces(self, storage):
        """Empty root returns zero counts."""
        report = storage.repair_workspaces()
        assert report["workspaces_scanned"] == 0
        assert report["scenarios_scanned"] == 0
        assert report["repairs"] == []

    def test_healthy_workspace_no_repairs(self, storage, tmp_path):
        """A valid workspace needs no repairs."""
        _make_workspace(tmp_path)
        report = storage.repair_workspaces()

        assert report["workspaces_scanned"] == 1
        assert report["repairs"] == []

    def test_healthy_workspace_with_scenario(self, storage, tmp_path):
        """Valid workspace + scenario yields zero repairs."""
        ws = _make_workspace(tmp_path)
        _make_scenario(ws)
        report = storage.repair_workspaces()

        assert report["workspaces_scanned"] == 1
        assert report["scenarios_scanned"] == 1
        assert report["repairs"] == []

    def test_repairs_missing_workspace_json(self, storage, tmp_path):
        """Should create workspace.json when missing."""
        ws_dir = tmp_path / "ws-missing"
        ws_dir.mkdir()
        (ws_dir / "scenarios").mkdir()

        report = storage.repair_workspaces()

        assert report["workspaces_scanned"] == 1
        assert len(report["repairs"]) == 1
        assert report["repairs"][0]["action"] == "created"
        # File should now be parseable
        with open(ws_dir / "workspace.json") as f:
            data = json.load(f)
        assert data["id"] == "ws-missing"

    def test_repairs_corrupted_workspace_json(self, storage, tmp_path):
        """Should repair a workspace.json with invalid JSON."""
        ws_dir = tmp_path / "ws-corrupt"
        ws_dir.mkdir()
        (ws_dir / "scenarios").mkdir()
        (ws_dir / "workspace.json").write_text("{invalid json content")

        report = storage.repair_workspaces()

        assert report["workspaces_scanned"] == 1
        assert len(report["repairs"]) == 1
        repair = report["repairs"][0]
        assert repair["action"] == "repaired"
        # Backup should exist
        assert (ws_dir / "workspace.json.corrupted").exists()
        # Repaired file should be valid
        with open(ws_dir / "workspace.json") as f:
            data = json.load(f)
        assert "id" in data

    def test_repairs_empty_workspace_json(self, storage, tmp_path):
        """Should repair an empty workspace.json file."""
        ws_dir = tmp_path / "ws-empty"
        ws_dir.mkdir()
        (ws_dir / "scenarios").mkdir()
        (ws_dir / "workspace.json").write_text("")

        report = storage.repair_workspaces()

        assert len(report["repairs"]) == 1
        assert report["repairs"][0]["action"] == "repaired"

    def test_repairs_workspace_json_missing_required_fields(self, storage, tmp_path):
        """Should repair workspace.json missing required fields."""
        ws_dir = tmp_path / "ws-partial"
        ws_dir.mkdir()
        (ws_dir / "scenarios").mkdir()
        (ws_dir / "workspace.json").write_text(json.dumps({"id": "ws-partial"}))

        report = storage.repair_workspaces()

        assert len(report["repairs"]) == 1
        assert report["repairs"][0]["action"] == "repaired"

    def test_repairs_missing_scenario_json(self, storage, tmp_path):
        """Should create scenario.json when missing."""
        ws = _make_workspace(tmp_path)
        sc_dir = ws / "scenarios" / "sc-missing"
        sc_dir.mkdir(parents=True)

        report = storage.repair_workspaces()

        assert report["scenarios_scanned"] == 1
        assert len(report["repairs"]) == 1
        assert report["repairs"][0]["action"] == "created"
        with open(sc_dir / "scenario.json") as f:
            data = json.load(f)
        assert data["id"] == "sc-missing"
        assert data["workspace_id"] == ws.name

    def test_repairs_corrupted_scenario_json(self, storage, tmp_path):
        """Should repair a scenario.json with invalid content."""
        ws = _make_workspace(tmp_path)
        sc_dir = ws / "scenarios" / "sc-corrupt"
        sc_dir.mkdir(parents=True)
        (sc_dir / "scenario.json").write_text("not valid json {{{")

        report = storage.repair_workspaces()

        assert report["scenarios_scanned"] == 1
        assert len(report["repairs"]) == 1
        assert report["repairs"][0]["action"] == "repaired"

    def test_skips_hidden_directories(self, storage, tmp_path):
        """Should skip directories starting with '.'."""
        hidden_dir = tmp_path / ".git"
        hidden_dir.mkdir()
        (hidden_dir / "workspace.json").write_text("{}")

        report = storage.repair_workspaces()
        assert report["workspaces_scanned"] == 0

    def test_skips_non_directory_entries(self, storage, tmp_path):
        """Should skip files in the workspaces root."""
        (tmp_path / "some_file.txt").write_text("hello")

        report = storage.repair_workspaces()
        assert report["workspaces_scanned"] == 0


# ==================== _repair_json_file ====================


@pytest.mark.fast
class TestRepairJsonFile:
    """Tests for the _repair_json_file helper."""

    def test_returns_none_if_file_ok(self, storage, tmp_path):
        """Returns None for a valid workspace.json."""
        ws = _make_workspace(tmp_path)
        ws_json = ws / "workspace.json"

        result = storage._repair_json_file(
            ws_json,
            storage._create_minimal_workspace_json,
            {"workspace_id": ws.name, "workspace_dir": ws},
        )
        assert result is None

    def test_returns_none_if_no_parent(self, storage, tmp_path):
        """Returns None when parent directory doesn't exist."""
        nonexistent = tmp_path / "nope" / "workspace.json"
        result = storage._repair_json_file(
            nonexistent,
            storage._create_minimal_workspace_json,
            {"workspace_id": "x", "workspace_dir": tmp_path},
        )
        assert result is None

    def test_creates_file_if_missing_but_parent_exists(self, storage, tmp_path):
        """Creates the JSON file if it doesn't exist but parent dir does."""
        ws_dir = tmp_path / "ws-new"
        ws_dir.mkdir()

        result = storage._repair_json_file(
            ws_dir / "workspace.json",
            storage._create_minimal_workspace_json,
            {"workspace_id": "ws-new", "workspace_dir": ws_dir},
        )
        assert result is not None
        assert result["action"] == "created"

    def test_backup_numbering_for_multiple_repairs(self, storage, tmp_path):
        """Multiple repairs should create numbered backups."""
        ws_dir = tmp_path / "ws-multi"
        ws_dir.mkdir()
        ws_json = ws_dir / "workspace.json"

        # First corrupt file + repair
        ws_json.write_text("{bad")
        storage._repair_json_file(
            ws_json,
            storage._create_minimal_workspace_json,
            {"workspace_id": "ws-multi", "workspace_dir": ws_dir},
        )
        assert (ws_dir / "workspace.json.corrupted").exists()

        # Second corrupt file + repair
        ws_json.write_text("{bad again")
        storage._repair_json_file(
            ws_json,
            storage._create_minimal_workspace_json,
            {"workspace_id": "ws-multi", "workspace_dir": ws_dir},
        )
        assert (ws_dir / "workspace.json.corrupted.1").exists()


# ==================== _try_salvage_json ====================


@pytest.mark.fast
class TestTrySalvageJson:
    """Tests for the _try_salvage_json helper."""

    def test_salvages_id_and_name(self, storage, tmp_path):
        """Should extract id and name from partially valid JSON."""
        f = tmp_path / "partial.json"
        f.write_text('{"id": "abc-123", "name": "My Workspace", broken}')

        salvaged = storage._try_salvage_json(f)
        assert salvaged["id"] == "abc-123"
        assert salvaged["name"] == "My Workspace"

    def test_salvages_workspace_id(self, storage, tmp_path):
        """Should extract workspace_id from scenario JSON."""
        f = tmp_path / "scenario.json"
        f.write_text('{"workspace_id": "ws-456" corrupt')

        salvaged = storage._try_salvage_json(f)
        assert salvaged["workspace_id"] == "ws-456"

    def test_salvages_description(self, storage, tmp_path):
        """Should extract description field."""
        f = tmp_path / "test.json"
        f.write_text('{"description": "A test workspace"')

        salvaged = storage._try_salvage_json(f)
        assert salvaged["description"] == "A test workspace"

    def test_salvages_dates(self, storage, tmp_path):
        """Should extract ISO date patterns."""
        f = tmp_path / "test.json"
        f.write_text('"created_at": "2025-06-15T10:30:00" broken')

        salvaged = storage._try_salvage_json(f)
        assert "2025-06-15T10:30:00" in salvaged["_salvaged_dates"]

    def test_returns_empty_dict_for_binary_content(self, storage, tmp_path):
        """Should return empty dict for unreadable content."""
        f = tmp_path / "binary.json"
        f.write_bytes(b"\x00\x01\x02\x03")

        salvaged = storage._try_salvage_json(f)
        assert isinstance(salvaged, dict)

    def test_returns_empty_dict_for_empty_file(self, storage, tmp_path):
        """Should return empty dict for empty file."""
        f = tmp_path / "empty.json"
        f.write_text("")

        salvaged = storage._try_salvage_json(f)
        assert salvaged == {}


# ==================== _create_minimal_workspace_json ====================


@pytest.mark.fast
class TestCreateMinimalWorkspaceJson:
    """Tests for _create_minimal_workspace_json."""

    def test_uses_context_workspace_id(self, storage):
        """Should use workspace_id from context."""
        context = {"workspace_id": "ws-abc", "workspace_dir": Path("/fake")}
        result = storage._create_minimal_workspace_json(context)

        assert result["id"] == "ws-abc"
        assert "Recovered Workspace" in result["name"]
        assert "created_at" in result
        assert "updated_at" in result

    def test_prefers_salvaged_data_but_keeps_the_folder_id(self, storage):
        """Salvaged name and description win; the id is always the folder's."""
        context = {"workspace_id": "ws-fallback", "workspace_dir": Path("/fake")}
        salvaged = {
            "id": "ws-original",
            "name": "Original Name",
            "description": "Saved desc",
        }
        result = storage._create_minimal_workspace_json(context, salvaged)

        assert result["id"] == "ws-fallback"
        assert result["name"] == "Original Name"
        assert result["description"] == "Saved desc"

    def test_uses_salvaged_dates(self, storage):
        """Should use salvaged dates when available."""
        context = {"workspace_id": "ws-1", "workspace_dir": Path("/fake")}
        salvaged = {"_salvaged_dates": ["2024-01-01T00:00:00", "2024-06-15T12:00:00"]}

        result = storage._create_minimal_workspace_json(context, salvaged)

        assert result["created_at"] == "2024-01-01T00:00:00"
        assert result["updated_at"] == "2024-06-15T12:00:00"


# ==================== _create_minimal_scenario_json ====================


@pytest.mark.fast
class TestCreateMinimalScenarioJson:
    """Tests for _create_minimal_scenario_json."""

    def test_uses_context_ids(self, storage):
        """Should use scenario_id and workspace_id from context."""
        context = {
            "workspace_id": "ws-1",
            "scenario_id": "sc-1",
            "scenario_dir": Path("/fake"),
        }
        result = storage._create_minimal_scenario_json(context)

        assert result["id"] == "sc-1"
        assert result["workspace_id"] == "ws-1"
        assert result["status"] == "not_run"
        assert result["config_overrides"] == {}

    def test_prefers_salvaged_data_but_keeps_the_folder_ids(self, storage):
        """Salvaged values win except ids, which are always the folders'."""
        context = {
            "workspace_id": "ws-fallback",
            "scenario_id": "sc-fallback",
            "scenario_dir": Path("/fake"),
        }
        salvaged = {
            "id": "sc-original",
            "workspace_id": "ws-original",
            "name": "Orig Scenario",
        }
        result = storage._create_minimal_scenario_json(context, salvaged)

        assert result["id"] == "sc-fallback"
        assert result["workspace_id"] == "ws-fallback"
        assert result["name"] == "Orig Scenario"


# ==================== cleanup_old_runs ====================


@pytest.mark.fast
class TestCleanupOldRuns:
    """Tests for cleanup_old_runs (supplements test_run_cleanup.py)."""

    def test_no_runs_dir(self, storage, tmp_path):
        """Returns empty result when runs/ directory doesn't exist."""
        ws = _make_workspace(tmp_path)
        sc = _make_scenario(ws)
        # Remove runs dir
        (sc / "runs").rmdir()

        result = storage.cleanup_old_runs(ws.name, "sc-1", max_runs=1)
        assert result["removed_count"] == 0

    def test_negative_max_runs_treated_as_unlimited(self, storage, tmp_path):
        """max_runs <= 0 should not prune anything."""
        ws = _make_workspace(tmp_path)
        sc = _make_scenario(ws)
        now = datetime.now(timezone.utc)
        for i in range(5):
            _make_run(sc, f"run-{i}", now - timedelta(hours=i))

        result = storage.cleanup_old_runs(ws.name, "sc-1", max_runs=-1)
        assert result["removed_count"] == 0

    def test_skips_non_directory_entries_in_runs(self, storage, tmp_path):
        """Non-directory entries in runs/ should be ignored."""
        ws = _make_workspace(tmp_path)
        sc = _make_scenario(ws)
        now = datetime.now(timezone.utc)
        _make_run(sc, "run-1", now)
        # Create a stray file in runs/
        (sc / "runs" / "stray_file.txt").write_text("hello")

        result = storage.cleanup_old_runs(ws.name, "sc-1", max_runs=1)
        # Should not count the file as a run, so no pruning
        assert result["removed_count"] == 0


# ==================== is_simulation_running ====================


@pytest.mark.fast
class TestIsSimulationRunning:
    """Tests for is_simulation_running."""

    def test_returns_false_when_no_scenarios_dir(self, storage, tmp_path):
        """Should return False when scenarios directory doesn't exist."""
        ws_dir = tmp_path / "ws-no-scenarios"
        ws_dir.mkdir()

        assert storage.is_simulation_running("ws-no-scenarios") is False

    def test_returns_false_when_no_running_scenarios(self, storage, tmp_path):
        """Should return False when no scenarios are running."""
        ws = _make_workspace(tmp_path)
        _make_scenario(ws, "sc-1")

        assert storage.is_simulation_running(ws.name) is False

    def test_returns_true_when_scenario_is_running(self, storage, tmp_path):
        """Should return True when a scenario has 'running' status."""
        ws = _make_workspace(tmp_path)
        sc_dir = ws / "scenarios" / "sc-running"
        sc_dir.mkdir(parents=True)
        (sc_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "id": "sc-running",
                    "workspace_id": ws.name,
                    "name": "Running Scenario",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "status": "running",
                }
            )
        )

        assert storage.is_simulation_running(ws.name) is True

    def test_ignores_corrupted_scenario_json(self, storage, tmp_path):
        """Should skip corrupted scenario.json files gracefully."""
        ws = _make_workspace(tmp_path)
        sc_dir = ws / "scenarios" / "sc-bad"
        sc_dir.mkdir(parents=True)
        (sc_dir / "scenario.json").write_text("not json")

        assert storage.is_simulation_running(ws.name) is False

    def test_ignores_non_directory_entries(self, storage, tmp_path):
        """Should skip files in the scenarios directory."""
        ws = _make_workspace(tmp_path)
        (ws / "scenarios" / "stray_file.txt").write_text("hello")

        assert storage.is_simulation_running(ws.name) is False

    def test_ignores_scenario_without_json(self, storage, tmp_path):
        """Should skip scenario directories without scenario.json."""
        ws = _make_workspace(tmp_path)
        (ws / "scenarios" / "sc-empty").mkdir()

        assert storage.is_simulation_running(ws.name) is False


# ==================== _deep_merge ====================


@pytest.mark.fast
class TestDeepMerge:
    """Tests for _deep_merge with _ATOMIC_SECTIONS support."""

    def test_basic_merge(self, storage):
        """Should merge non-overlapping keys."""
        base = {"a": 1}
        overrides = {"b": 2}
        result = storage._deep_merge(base, overrides)
        assert result == {"a": 1, "b": 2}

    def test_override_replaces_scalar(self, storage):
        """Override should replace scalar values."""
        base = {"a": 1}
        overrides = {"a": 99}
        result = storage._deep_merge(base, overrides)
        assert result == {"a": 99}

    def test_deep_merges_nested_dicts(self, storage):
        """Should recursively merge nested dictionaries."""
        base = {"simulation": {"start_year": 2025, "end_year": 2027}}
        overrides = {"simulation": {"start_year": 2026}}
        result = storage._deep_merge(base, overrides)
        assert result == {"simulation": {"start_year": 2026, "end_year": 2027}}

    def test_atomic_section_promotion_hazard(self, storage):
        """promotion_hazard should be replaced atomically, not deep-merged."""
        base = {
            "promotion_hazard": {
                "base_rate": 0.05,
                "level_dampener_factor": 0.1,
                "age_multipliers": [{"age_band": "25-34", "multiplier": 1.2}],
            }
        }
        overrides = {
            "promotion_hazard": {
                "base_rate": 0.08,
            }
        }
        result = storage._deep_merge(base, overrides)
        # Should be fully replaced, NOT merged
        assert result["promotion_hazard"] == {"base_rate": 0.08}
        assert "level_dampener_factor" not in result["promotion_hazard"]

    def test_atomic_section_age_bands(self, storage):
        """age_bands should be replaced atomically."""
        base = {"age_bands": [{"band_id": 1}]}
        overrides = {"age_bands": [{"band_id": 2}, {"band_id": 3}]}
        result = storage._deep_merge(base, overrides)
        assert result["age_bands"] == [{"band_id": 2}, {"band_id": 3}]

    def test_atomic_section_tenure_bands(self, storage):
        """tenure_bands should be replaced atomically."""
        base = {"tenure_bands": [{"band_id": 1}]}
        overrides = {"tenure_bands": [{"band_id": 5}]}
        result = storage._deep_merge(base, overrides)
        assert result["tenure_bands"] == [{"band_id": 5}]

    def test_non_atomic_dict_is_deep_merged(self, storage):
        """Regular dict sections should be deep-merged."""
        base = {"employer_match": {"active_formula": "simple", "match_rate": 0.5}}
        overrides = {"employer_match": {"match_rate": 0.75}}
        result = storage._deep_merge(base, overrides)
        assert result["employer_match"] == {
            "active_formula": "simple",
            "match_rate": 0.75,
        }

    def test_does_not_mutate_base(self, storage):
        """Should not mutate the base dictionary."""
        base = {"a": {"b": 1}}
        overrides = {"a": {"c": 2}}
        storage._deep_merge(base, overrides)
        assert base == {"a": {"b": 1}}

    def test_empty_overrides(self, storage):
        """Empty overrides should return a copy of base."""
        base = {"x": 1}
        result = storage._deep_merge(base, {})
        assert result == {"x": 1}
        assert result is not base


# ==================== _inject_seed_config_defaults ====================


@pytest.mark.fast
class TestInjectSeedConfigDefaults:
    """Tests for _inject_seed_config_defaults."""

    def test_skips_when_keys_already_present(self, storage):
        """Should not overwrite existing config keys."""
        merged = {
            "promotion_hazard": {"base_rate": 0.99},
            "age_bands": [{"band_id": 1}],
            "tenure_bands": [{"band_id": 1}],
        }

        # Even if the services raise, nothing should change since keys exist
        storage._inject_seed_config_defaults(merged)

        assert merged["promotion_hazard"]["base_rate"] == 0.99

    def test_injects_promotion_hazard_when_missing(self, storage):
        """Should inject promotion_hazard from CSV when key is absent."""
        mock_service = MagicMock()
        mock_config = MagicMock()
        mock_config.base.base_rate = 0.05
        mock_config.base.level_dampener_factor = 0.1
        mock_config.age_multipliers = []
        mock_config.tenure_multipliers = []
        mock_service.read_all.return_value = mock_config

        merged: Dict[str, Any] = {"age_bands": [], "tenure_bands": []}
        with patch(
            "planalign_api.services.promotion_hazard_service.PromotionHazardService",
            return_value=mock_service,
        ):
            storage._inject_seed_config_defaults(merged)

        assert "promotion_hazard" in merged
        assert merged["promotion_hazard"]["base_rate"] == 0.05

    def test_injects_bands_when_missing(self, storage):
        """Should inject age_bands and tenure_bands from CSV when absent."""
        mock_service = MagicMock()
        mock_band_config = MagicMock()
        mock_age_band = MagicMock()
        mock_age_band.band_id = 1
        mock_age_band.band_label = "25-34"
        mock_age_band.min_value = 25
        mock_age_band.max_value = 35
        mock_age_band.display_order = 1
        mock_band_config.age_bands = [mock_age_band]

        mock_tenure_band = MagicMock()
        mock_tenure_band.band_id = 1
        mock_tenure_band.band_label = "0-2"
        mock_tenure_band.min_value = 0
        mock_tenure_band.max_value = 2
        mock_tenure_band.display_order = 1
        mock_band_config.tenure_bands = [mock_tenure_band]

        mock_service.read_band_configs.return_value = mock_band_config

        merged: Dict[str, Any] = {"promotion_hazard": {}}
        with (
            patch(
                "planalign_api.services.promotion_hazard_service.PromotionHazardService"
            ),
            patch(
                "planalign_api.services.band_service.BandService",
                return_value=mock_service,
            ),
        ):
            storage._inject_seed_config_defaults(merged)

        assert len(merged["age_bands"]) == 1
        assert merged["age_bands"][0]["band_label"] == "25-34"
        assert len(merged["tenure_bands"]) == 1
        assert merged["tenure_bands"][0]["band_label"] == "0-2"

    def test_handles_promotion_hazard_error_gracefully(self, storage):
        """Should not raise when promotion hazard service fails."""
        merged: Dict[str, Any] = {}
        with patch(
            "planalign_api.services.promotion_hazard_service.PromotionHazardService",
            side_effect=Exception("CSV not found"),
        ):
            storage._inject_seed_config_defaults(merged)
        assert "promotion_hazard" not in merged

    def test_handles_band_service_error_gracefully(self, storage):
        """Should not raise when band service fails."""
        merged: Dict[str, Any] = {"promotion_hazard": {}}
        with (
            patch(
                "planalign_api.services.promotion_hazard_service.PromotionHazardService"
            ),
            patch(
                "planalign_api.services.band_service.BandService",
                side_effect=Exception("band CSV not found"),
            ),
        ):
            storage._inject_seed_config_defaults(merged)
        assert "age_bands" not in merged
        assert "tenure_bands" not in merged


@pytest.mark.fast
class TestRunResultStorage:
    def test_allocates_distinct_run_directories_exclusively(self, storage, tmp_path):
        workspace = _make_workspace(tmp_path)
        _make_scenario(workspace)
        first = str(uuid.uuid4())
        second = str(uuid.uuid4())

        first_path = storage.allocate_run_directory("ws-1", "sc-1", first)
        second_path = storage.allocate_run_directory("ws-1", "sc-1", second)

        assert first_path != second_path
        with pytest.raises(FileExistsError):
            storage.allocate_run_directory("ws-1", "sc-1", first)

    def test_publish_and_explicit_current_run_deletion(self, storage, tmp_path):
        workspace = _make_workspace(tmp_path)
        scenario = _make_scenario(workspace)
        run_id = str(uuid.uuid4())
        run_dir = scenario / "runs" / run_id
        run_dir.mkdir()
        with duckdb.connect(str(run_dir / "simulation.duckdb")) as connection:
            connection.execute("CREATE TABLE marker (value INTEGER)")
        (run_dir / "run_metadata.json").write_text(
            json.dumps({"run_id": run_id, "status": "completed"})
        )

        selected = storage.publish_current_result("ws-1", "sc-1", run_id)

        assert selected == run_dir / "simulation.duckdb"
        with pytest.raises(ValueError, match="current"):
            storage.delete_run("ws-1", "sc-1", run_id)
        assert storage.delete_run("ws-1", "sc-1", run_id, allow_current_result=True)
        assert not (scenario / "current_result.json").exists()
        assert not run_dir.exists()


# ==================== Deletion path containment ====================


# Fixed, not uuid4(): these feed parametrize IDs below, and pytest-xdist requires
# every worker to collect an identical test list (#648).
WORKSPACE_ID = "7f3c2a1e-4b5d-4c6e-8f90-1a2b3c4d5e6f"
SCENARIO_ID = "0e9d8c7b-6a5f-4e3d-9c2b-1a0f9e8d7c6b"
OTHER_WORKSPACE_ID = "5a4b3c2d-1e0f-4a9b-8c7d-6e5f4a3b2c1d"

TRAVERSAL_IDS = [
    ".",
    "..",
    "../..",
    f"../{OTHER_WORKSPACE_ID}",
    "..%2f..",
    "%2e%2e",
    "%2e%2e%2fescape",
    "sub/../../escape",
    "sub/dir",
    "..\\evil",
    "C:\\Windows",
    "/etc/passwd",
    "/absolute/path",
    "not-a-uuid",
    "12345",
    WORKSPACE_ID.upper(),
    WORKSPACE_ID.replace("-", ""),
    f"{WORKSPACE_ID}/../{WORKSPACE_ID}",
]


def _make_canonical_workspace(tmp_path: Path) -> Path:
    ws_dir = tmp_path / WORKSPACE_ID
    (ws_dir / "scenarios" / SCENARIO_ID).mkdir(parents=True)
    (ws_dir / "workspace.json").write_text(
        json.dumps(
            {
                "id": WORKSPACE_ID,
                "name": "Canonical",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    )
    (ws_dir / "scenarios" / SCENARIO_ID / "scenario.json").write_text(
        json.dumps(
            {
                "id": SCENARIO_ID,
                "workspace_id": WORKSPACE_ID,
                "name": "Canonical Scenario",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    )
    (ws_dir / "scenarios" / SCENARIO_ID / "runs").mkdir()
    return ws_dir


@pytest.mark.fast
class TestDeletionPathContainment:
    """delete_workspace/delete_scenario must never rmtree outside the root."""

    @pytest.fixture(autouse=True)
    def spy_rmtree(self, monkeypatch):
        """Record every shutil.rmtree call target for containment assertions."""
        calls = []
        original = shutil.rmtree

        def _record(path, *args, **kwargs):
            calls.append(Path(path))
            return original(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "rmtree", _record)
        self.rmtree_calls = calls

    @pytest.fixture
    def guarded(self, storage, tmp_path):
        _make_canonical_workspace(tmp_path)
        # A sibling workspace that traversal payloads commonly aim at.
        sibling = tmp_path / OTHER_WORKSPACE_ID
        sibling.mkdir()
        (sibling / "keep.txt").write_text("do not delete")
        return storage

    def test_delete_workspace_success(self, guarded, tmp_path):
        assert guarded.delete_workspace(WORKSPACE_ID) is True
        assert not (tmp_path / WORKSPACE_ID).exists()
        assert len(self.rmtree_calls) == 1
        assert self.rmtree_calls[0].parent == tmp_path.resolve()

    def test_delete_scenario_success(self, guarded, tmp_path):
        assert guarded.delete_scenario(WORKSPACE_ID, SCENARIO_ID) is True
        scenario_root = (tmp_path / WORKSPACE_ID / "scenarios").resolve()
        assert len(self.rmtree_calls) == 1
        assert self.rmtree_calls[0].parent == scenario_root

    def test_every_rmtree_target_is_direct_child_of_workspaces_root(
        self, guarded, tmp_path
    ):
        for bad_id in TRAVERSAL_IDS:
            with pytest.raises((PathGuardError, ProtectedPathError)):
                guarded.delete_workspace(bad_id)
            with pytest.raises((PathGuardError, ProtectedPathError)):
                guarded.delete_scenario(bad_id, bad_id)
        resolved_root = tmp_path.resolve()
        for call_path in self.rmtree_calls:
            assert call_path.resolve().parent == resolved_root
        # Nothing outside the intended tree was touched.
        assert (tmp_path / OTHER_WORKSPACE_ID / "keep.txt").exists()

    @pytest.mark.parametrize("bad_id", TRAVERSAL_IDS)
    def test_delete_workspace_rejects_traversal_ids(self, guarded, bad_id):
        with pytest.raises((PathGuardError, ProtectedPathError)):
            guarded.delete_workspace(bad_id)

    @pytest.mark.parametrize("bad_id", TRAVERSAL_IDS)
    def test_delete_scenario_rejects_traversal_ids(self, guarded, bad_id):
        with pytest.raises((PathGuardError, ProtectedPathError)):
            guarded.delete_scenario(WORKSPACE_ID, bad_id)
        with pytest.raises((PathGuardError, ProtectedPathError)):
            guarded.delete_scenario(bad_id, SCENARIO_ID)
        # The legitimate scenario survives every rejected attempt.
        scenarios_dir = Path(guarded.workspaces_root) / WORKSPACE_ID / "scenarios"
        assert (scenarios_dir / SCENARIO_ID / "scenario.json").exists()

    def test_malformed_ids_raise_path_guard_error(self, guarded):
        for bad_id in (".", "..", "%2e%2e", "not-a-uuid", WORKSPACE_ID.upper()):
            with pytest.raises(PathGuardError):
                guarded.delete_workspace(bad_id)

    def test_missing_canonical_uuid_is_protected_path_error(self, guarded):
        missing = str(uuid.uuid4())
        with pytest.raises(ProtectedPathError):
            guarded.delete_workspace(missing)

    def test_symlinked_workspace_is_refused(self, storage, tmp_path):
        _make_canonical_workspace(tmp_path)
        outside = tmp_path.parent / "outside-target"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep")
        link = tmp_path / OTHER_WORKSPACE_ID
        link.symlink_to(outside)

        with pytest.raises(ProtectedPathError):
            storage.delete_workspace(OTHER_WORKSPACE_ID)
        assert (outside / "precious.txt").exists()

    def test_symlinked_scenario_is_refused(self, storage, tmp_path):
        _make_canonical_workspace(tmp_path)
        outside = tmp_path.parent / "outside-scenario"
        outside.mkdir()
        scenarios_root = tmp_path / WORKSPACE_ID / "scenarios"
        (scenarios_root / OTHER_WORKSPACE_ID).symlink_to(outside)

        with pytest.raises(ProtectedPathError):
            storage.delete_scenario(WORKSPACE_ID, OTHER_WORKSPACE_ID)
        assert outside.exists()

    def test_scenario_under_symlinked_workspace_is_refused(self, storage, tmp_path):
        _make_canonical_workspace(tmp_path)
        outside = tmp_path / "outside-workspace"
        outside_scenario = outside / "scenarios" / SCENARIO_ID
        outside_scenario.mkdir(parents=True)
        (outside / "workspace.json").write_text(json.dumps({"id": WORKSPACE_ID}))
        (outside_scenario / "scenario.json").write_text(
            json.dumps({"id": SCENARIO_ID, "workspace_id": WORKSPACE_ID})
        )

        original_workspace = tmp_path / WORKSPACE_ID
        backup_workspace = tmp_path / f"{WORKSPACE_ID}-backup"
        original_workspace.rename(backup_workspace)
        original_workspace.symlink_to(outside, target_is_directory=True)

        with pytest.raises(ProtectedPathError):
            storage.delete_scenario(WORKSPACE_ID, SCENARIO_ID)
        assert outside_scenario.exists()

    def test_missing_marker_refuses_deletion(self, storage, tmp_path):
        bare_dir = tmp_path / WORKSPACE_ID
        bare_dir.mkdir()

        with pytest.raises(ProtectedPathError, match="marker"):
            storage.delete_workspace(WORKSPACE_ID)
        assert bare_dir.exists()

    def test_marker_identity_mismatch_refuses_workspace_deletion(
        self, storage, tmp_path
    ):
        ws_dir = tmp_path / WORKSPACE_ID
        ws_dir.mkdir()
        (ws_dir / "workspace.json").write_text(json.dumps({"id": str(uuid.uuid4())}))

        with pytest.raises(ProtectedPathError, match="identity"):
            storage.delete_workspace(WORKSPACE_ID)
        assert ws_dir.exists()

    def test_marker_identity_mismatch_refuses_scenario_deletion(
        self, storage, tmp_path
    ):
        ws_dir = tmp_path / WORKSPACE_ID
        (ws_dir / "scenarios" / SCENARIO_ID).mkdir(parents=True)
        (ws_dir / "workspace.json").write_text(json.dumps({"id": WORKSPACE_ID}))
        (ws_dir / "scenarios" / SCENARIO_ID / "scenario.json").write_text(
            json.dumps({"id": str(uuid.uuid4()), "workspace_id": WORKSPACE_ID})
        )

        with pytest.raises(ProtectedPathError, match="identity"):
            storage.delete_scenario(WORKSPACE_ID, SCENARIO_ID)
        assert (ws_dir / "scenarios" / SCENARIO_ID).exists()

    def test_stale_stored_workspace_id_does_not_block_scenario_deletion(
        self, storage, tmp_path
    ):
        """Scenarios imported by earlier releases kept the source workspace id."""
        ws_dir = tmp_path / WORKSPACE_ID
        (ws_dir / "scenarios" / SCENARIO_ID).mkdir(parents=True)
        (ws_dir / "workspace.json").write_text(json.dumps({"id": WORKSPACE_ID}))
        (ws_dir / "scenarios" / SCENARIO_ID / "scenario.json").write_text(
            json.dumps({"id": SCENARIO_ID, "workspace_id": str(uuid.uuid4())})
        )

        assert storage.delete_scenario(WORKSPACE_ID, SCENARIO_ID) is True
        assert not (ws_dir / "scenarios" / SCENARIO_ID).exists()

    def test_database_cleanup_removes_spill_folders(self, storage, tmp_path):
        _make_canonical_workspace(tmp_path)
        scenario_dir = tmp_path / WORKSPACE_ID / "scenarios" / SCENARIO_ID
        run_id = str(uuid.uuid4())
        run_dir = scenario_dir / "runs" / run_id
        run_dir.mkdir()
        (run_dir / "run_metadata.json").write_text(json.dumps({"run_id": run_id}))
        for directory in (scenario_dir, run_dir):
            spill = directory / "simulation.duckdb.tmp"
            spill.mkdir()
            (spill / "duckdb_temp_storage_DEFAULT-0.tmp").write_bytes(b"x")

        assert storage.delete_scenario_database(WORKSPACE_ID, SCENARIO_ID) is True

        assert not (scenario_dir / "simulation.duckdb.tmp").exists()
        assert not (run_dir / "simulation.duckdb.tmp").exists()
        assert (run_dir / "run_metadata.json").exists()

    def test_database_cleanup_does_not_follow_spill_folder_symlinks(
        self, storage, tmp_path
    ):
        _make_canonical_workspace(tmp_path)
        scenario_dir = tmp_path / WORKSPACE_ID / "scenarios" / SCENARIO_ID
        outside = tmp_path / "outside-spill"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep")
        link = scenario_dir / "simulation.duckdb.tmp"
        link.symlink_to(outside, target_is_directory=True)

        assert storage.delete_scenario_database(WORKSPACE_ID, SCENARIO_ID) is False

        assert link.is_symlink()
        assert (outside / "precious.txt").exists()

    def test_database_cleanup_does_not_follow_run_symlinks(self, storage, tmp_path):
        _make_canonical_workspace(tmp_path)
        scenario_dir = tmp_path / WORKSPACE_ID / "scenarios" / SCENARIO_ID
        outside = tmp_path / "outside-run"
        outside.mkdir()
        (outside / "simulation.duckdb").write_bytes(b"keep")
        (scenario_dir / "runs" / str(uuid.uuid4())).symlink_to(
            outside, target_is_directory=True
        )

        storage.delete_scenario_database(WORKSPACE_ID, SCENARIO_ID)

        assert (outside / "simulation.duckdb").exists()

    def test_delete_run_rejects_traversal_and_symlink_targets(self, storage, tmp_path):
        _make_canonical_workspace(tmp_path)
        scenario_dir = tmp_path / WORKSPACE_ID / "scenarios" / SCENARIO_ID
        outside = tmp_path / "outside-run"
        outside.mkdir()
        (outside / "precious.txt").write_text("keep")

        assert storage.delete_run(WORKSPACE_ID, SCENARIO_ID, "../outside-run") is False
        symlink_id = str(uuid.uuid4())
        (scenario_dir / "runs" / symlink_id).symlink_to(
            outside, target_is_directory=True
        )
        assert storage.delete_run(WORKSPACE_ID, SCENARIO_ID, symlink_id) is False
        assert (outside / "precious.txt").exists()


@pytest.mark.fast
class TestHireDateCutoffCrossLayerPrecedence:
    """Scenario hire-date limits override workspace limits regardless of key (#1426)."""

    @staticmethod
    def _minimal_base(extra: Dict[str, Any]) -> Dict[str, Any]:
        base = _simulation_base_config()
        base.pop("dc_plan", None)
        base["employer_core_contribution"] = {
            "enabled": True,
            "status": "flat",
            "contribution_rate": 0.03,
        }
        base["employer_match"] = {"apply_eligibility": True}
        return {**base, **extra}

    @pytest.mark.parametrize(
        ("section_key", "dc_plan_key"),
        [
            ("employer_core_contribution", "core_hired_on_or_after"),
            ("employer_match", "match_hired_on_or_after"),
        ],
    )
    def test_workspace_studio_key_overridden_by_scenario_engine_key(
        self, tmp_path: Path, section_key: str, dc_plan_key: str
    ) -> None:
        from planalign_api.services.simulation.run_archiver import _effective_config

        storage = WorkspaceStorage(workspaces_root=tmp_path)
        base = self._minimal_base({"dc_plan": {dc_plan_key: "2013-01-01"}})
        base_snapshot = json.dumps(base, sort_keys=True)
        overrides = {section_key: {"eligibility": {"hired_on_or_after": "2015-01-01"}}}

        merged = storage._merge_config(
            _workspace_config(base), _scenario_config(overrides)
        )
        # Base workspace dict must never be mutated.
        assert json.dumps(base, sort_keys=True) == base_snapshot

        cfg = SimulationConfig.model_validate(merged)
        dbt_vars = to_dbt_vars(cfg)
        assert dbt_vars[section_key]["eligibility"]["hired_on_or_after"] == "2015-01-01"

        archived = _effective_config(merged)
        assert archived[section_key]["eligibility"]["hired_on_or_after"] == "2015-01-01"
        assert archived["dc_plan"][dc_plan_key] == "2015-01-01"

    @pytest.mark.parametrize(
        ("section_key", "dc_plan_key"),
        [
            ("employer_core_contribution", "core_hired_on_or_after"),
            ("employer_match", "match_hired_on_or_after"),
        ],
    )
    def test_workspace_studio_key_cleared_by_scenario_engine_null(
        self, tmp_path: Path, section_key: str, dc_plan_key: str
    ) -> None:
        from planalign_api.services.simulation.run_archiver import _effective_config

        storage = WorkspaceStorage(workspaces_root=tmp_path)
        base = self._minimal_base({"dc_plan": {dc_plan_key: "2013-01-01"}})
        overrides = {section_key: {"eligibility": {"hired_on_or_after": None}}}

        merged = storage._merge_config(
            _workspace_config(base), _scenario_config(overrides)
        )
        cfg = SimulationConfig.model_validate(merged)
        dbt_vars = to_dbt_vars(cfg)
        assert "hired_on_or_after" not in dbt_vars.get(section_key, {}).get(
            "eligibility", {}
        )

        archived = _effective_config(merged)
        assert "hired_on_or_after" not in archived.get(section_key, {}).get(
            "eligibility", {}
        )
        # A cleared limit is archived the same as one that was never set (#1427).
        assert dc_plan_key not in archived["dc_plan"]

    @pytest.mark.parametrize(
        ("section_key", "dc_plan_key"),
        [
            ("employer_core_contribution", "core_hired_on_or_after"),
            ("employer_match", "match_hired_on_or_after"),
        ],
    )
    def test_workspace_engine_key_overridden_and_cleared_by_scenario_studio_key(
        self, tmp_path: Path, section_key: str, dc_plan_key: str
    ) -> None:
        from planalign_api.services.simulation.run_archiver import _effective_config

        storage = WorkspaceStorage(workspaces_root=tmp_path)
        base = self._minimal_base({})
        base[section_key]["eligibility"] = {"hired_on_or_after": "2013-01-01"}

        # Override with a new date via Studio key.
        merged_set = storage._merge_config(
            _workspace_config(base),
            _scenario_config({"dc_plan": {dc_plan_key: "2018-06-01"}}),
        )
        dbt_vars_set = to_dbt_vars(SimulationConfig.model_validate(merged_set))
        assert (
            dbt_vars_set[section_key]["eligibility"]["hired_on_or_after"]
            == "2018-06-01"
        )
        archived_set = _effective_config(merged_set)
        assert (
            archived_set[section_key]["eligibility"]["hired_on_or_after"]
            == "2018-06-01"
        )

        # Clear with explicit null via Studio key.
        merged_clear = storage._merge_config(
            _workspace_config(base),
            _scenario_config({"dc_plan": {dc_plan_key: None}}),
        )
        dbt_vars_clear = to_dbt_vars(SimulationConfig.model_validate(merged_clear))
        assert "hired_on_or_after" not in dbt_vars_clear.get(section_key, {}).get(
            "eligibility", {}
        )
        archived_clear = _effective_config(merged_clear)
        assert "hired_on_or_after" not in archived_clear.get(section_key, {}).get(
            "eligibility", {}
        )

    @pytest.mark.parametrize(
        ("section_key", "dc_plan_key"),
        [
            ("employer_core_contribution", "core_hired_on_or_after"),
            ("employer_match", "match_hired_on_or_after"),
        ],
    )
    def test_scenario_engine_blank_string_is_still_rejected(
        self, tmp_path: Path, section_key: str, dc_plan_key: str
    ) -> None:
        storage = WorkspaceStorage(workspaces_root=tmp_path)
        base = self._minimal_base({"dc_plan": {dc_plan_key: "2013-01-01"}})
        overrides = {section_key: {"eligibility": {"hired_on_or_after": ""}}}
        # Bypass Scenario's own validator to simulate a hand-edited overrides file.
        raw_scenario = Scenario.model_construct(
            id="scenario-blank",
            workspace_id="workspace-match-response",
            name="Blank scenario",
            config_overrides=overrides,
            created_at=datetime.now(timezone.utc),
        )
        merged = storage._merge_config(_workspace_config(base), raw_scenario)
        with pytest.raises(ValueError, match="hired_on_or_after"):
            SimulationConfig.model_validate(merged)

    def test_configs_without_hire_date_cutoffs_are_unaffected(
        self, tmp_path: Path
    ) -> None:
        storage = WorkspaceStorage(workspaces_root=tmp_path)
        base = self._minimal_base({})
        overrides = {"simulation": {"random_seed": 99}}
        merged = storage._merge_config(
            _workspace_config(base), _scenario_config(overrides)
        )
        assert "dc_plan" not in merged
        assert "eligibility" not in merged["employer_core_contribution"]
        assert "eligibility" not in merged["employer_match"]
        assert merged["simulation"]["random_seed"] == 99

    def test_mirrored_diff_folds_cross_layer_override_into_one_difference(
        self, tmp_path: Path
    ) -> None:
        from planalign_api.models.comparison import ConfigDelta
        from planalign_api.services.setting_mirrors import fold_mirrored
        from planalign_api.services.simulation.run_archiver import _effective_config

        storage = WorkspaceStorage(workspaces_root=tmp_path)
        base = self._minimal_base({"dc_plan": {"core_hired_on_or_after": "2013-01-01"}})
        inherited = _effective_config(
            storage._merge_config(_workspace_config(base), _scenario_config({}))
        )
        overridden = _effective_config(
            storage._merge_config(
                _workspace_config(base),
                _scenario_config(
                    {
                        "employer_core_contribution": {
                            "eligibility": {"hired_on_or_after": "2015-01-01"}
                        }
                    }
                ),
            )
        )
        deltas = [
            ConfigDelta(
                path="dc_plan.core_hired_on_or_after",
                status="changed",
                a=inherited["dc_plan"]["core_hired_on_or_after"],
                b=overridden["dc_plan"]["core_hired_on_or_after"],
            ),
            ConfigDelta(
                path="employer_core_contribution.eligibility.hired_on_or_after",
                status="changed",
                a=inherited["employer_core_contribution"]["eligibility"][
                    "hired_on_or_after"
                ],
                b=overridden["employer_core_contribution"]["eligibility"][
                    "hired_on_or_after"
                ],
            ),
        ]
        folded = fold_mirrored(deltas)
        assert [d.path for d in folded] == ["dc_plan.core_hired_on_or_after"]
        assert folded[0].a == "2013-01-01"
        assert folded[0].b == "2015-01-01"
