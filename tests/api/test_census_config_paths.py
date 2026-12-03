"""Workspace and scenario configs show the census relative to the workspace (#1311).

What is stored stays as it was: a config Studio loads and saves unchanged
keeps its census path byte for byte.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml
from fastapi.testclient import TestClient

from planalign_api.models.scenario import ScenarioCreate
from planalign_api.services.client_paths import WorkspacePaths
from planalign_api.services.path_guard import (
    CensusOutsideWorkspaceError,
    PathGuardError,
)
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = [pytest.mark.fast]


def _paths(tmp_path: Path) -> WorkspacePaths:
    root = tmp_path / "workspaces"
    (root / "ws-1" / "data").mkdir(parents=True)
    (root / "ws-2" / "data").mkdir(parents=True)
    return WorkspacePaths(workspace_dir=root / "ws-1", workspaces_root=root)


def test_census_for_client(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    root = paths.workspaces_root.resolve()

    assert paths.census_for_client(str(root / "ws-1" / "data" / "c.parquet")) == (
        "data/c.parquet"
    )
    assert paths.census_for_client(str(root / "ws-2" / "data" / "c.parquet")) == (
        "../ws-2/data/c.parquet"
    )
    # Outside the workspaces root: the file name only.
    assert paths.census_for_client(str(tmp_path / "elsewhere" / "c.parquet")) == (
        "c.parquet"
    )
    # A relative stored value (the defaults' repo path) is shown as stored.
    assert paths.census_for_client("data/census_preprocessed.parquet") == (
        "data/census_preprocessed.parquet"
    )


def test_census_from_client_restores_the_stored_value(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    inside = str(paths.workspace_dir / "data" / ".." / "data" / "c.parquet")
    outside = str(tmp_path / "elsewhere" / "c.parquet")

    for stored in (inside, outside, "data/census_preprocessed.parquet"):
        shown = paths.census_for_client(stored)
        assert paths.census_from_client(shown, [stored]) == stored


def test_blank_census_from_client_is_kept(tmp_path: Path) -> None:
    paths = _paths(tmp_path)

    for blank in ("", "  "):
        assert paths.census_from_client(blank, []) == blank


def test_foreign_absolute_census_shows_only_the_file_name(tmp_path: Path) -> None:
    paths = _paths(tmp_path)

    for stored in (
        r"C:\Users\someone\census.parquet",
        r"\\server\share\census.parquet",
        "/srv/data/census.parquet",
    ):
        shown = paths.census_for_client(stored)
        assert shown == "census.parquet"
        assert paths.census_from_client(shown, [stored]) == stored


def test_census_from_client_new_and_refused_paths(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    root = paths.workspaces_root.resolve()

    # A new relative or absolute path in the workspace is stored as the file's
    # location on disk.
    assert paths.census_from_client("data/new.parquet", []) == str(
        root / "ws-1" / "data" / "new.parquet"
    )
    assert paths.census_from_client(str(root / "ws-1" / "data" / "a.parquet"), []) == (
        str(root / "ws-1" / "data" / "a.parquet")
    )
    # Anything outside the workspace is refused on save (#1349).
    for sent in (
        "../ws-2/data/c.parquet",
        "../../escape.parquet",
        str(tmp_path / "elsewhere" / "c.parquet"),
    ):
        with pytest.raises(CensusOutsideWorkspaceError):
            paths.census_from_client(sent, [])
    with pytest.raises(PathGuardError):
        paths.census_from_client("data/\x00.parquet", [])
    # A value saved before #1349 still round-trips unchanged.
    legacy = str(root / "ws-2" / "data" / "c.parquet")
    assert paths.census_from_client("../ws-2/data/c.parquet", [legacy]) == legacy


def test_config_round_trip_keeps_other_keys(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    stored = {
        "setup": {
            "census_parquet_path": str(paths.workspace_dir / "data" / "c.parquet")
        },
        "data_sources": {"census_parquet_path": str(tmp_path / "x" / "c.parquet")},
        "simulation": {"start_year": 2025},
    }

    shown = paths.config_for_client(stored)

    assert shown["setup"] == {"census_parquet_path": "data/c.parquet"}
    assert shown["data_sources"] == {"census_parquet_path": "c.parquet"}
    assert shown["simulation"] is stored["simulation"]
    assert paths.config_from_client(shown, stored) == stored
    assert stored["setup"]["census_parquet_path"].startswith(str(paths.workspace_dir))


# --------------------------------------------------------------------- routes


@pytest.fixture()
def client(client_factory: Callable[..., TestClient]) -> TestClient:
    return client_factory(None)


def _census_config(path: str) -> dict[str, Any]:
    return {
        "setup": {"census_parquet_path": path},
        "data_sources": {"census_parquet_path": path},
    }


def _workspace(client: TestClient, tmp_path: Path) -> tuple[str, Path]:
    created = client.post("/api/workspaces", json={"name": "Census paths"})
    assert created.status_code == 201
    workspace_id = created.json()["id"]
    workspace_dir = tmp_path / "workspaces" / workspace_id
    (workspace_dir / "data").mkdir()
    census = workspace_dir / "data" / "census.parquet"
    census.write_bytes(b"")
    return workspace_id, census


def _legacy_scenario(
    client: TestClient,
    tmp_path: Path,
    workspace_id: str,
    census: str,
    name: str = "S",
) -> dict[str, Any]:
    """A scenario saved before #1349 with a census outside its workspace."""
    storage = WorkspaceStorage(tmp_path / "workspaces")
    created = storage.create_scenario(
        workspace_id,
        ScenarioCreate(name=name, config_overrides=_census_config(census)),
    )
    assert created is not None
    shown = client.get(f"/api/workspaces/{workspace_id}/scenarios/{created.id}")
    return shown.json()


def test_workspace_config_round_trip(client: TestClient, tmp_path: Path) -> None:
    workspace_id, census = _workspace(client, tmp_path)
    url = f"/api/workspaces/{workspace_id}"
    base_config = client.get(url).json()["base_config"]
    base_config.update(_census_config(str(census)))
    # An older client sends the absolute path; it is stored as sent.
    saved = client.put(url, json={"base_config": base_config})
    assert saved.status_code == 200
    config_file = census.parent.parent / "base_config.yaml"
    before = config_file.read_bytes()

    shown = client.get(url)
    assert shown.json()["base_config"]["setup"]["census_parquet_path"] == (
        "data/census.parquet"
    )
    assert str(tmp_path) not in shown.text

    again = client.put(url, json={"base_config": shown.json()["base_config"]})
    assert again.status_code == 200
    assert config_file.read_bytes() == before
    assert str(tmp_path) not in again.text


def test_scenario_config_round_trip(client: TestClient, tmp_path: Path) -> None:
    workspace_id, census = _workspace(client, tmp_path)
    outside = str(tmp_path / "elsewhere" / "census.parquet")
    refused = client.post(
        f"/api/workspaces/{workspace_id}/scenarios",
        json={"name": "S", "config_overrides": _census_config(outside)},
    )
    assert refused.status_code == 400
    assert str(tmp_path) not in refused.text
    scenario = _legacy_scenario(client, tmp_path, workspace_id, outside)
    assert scenario["config_overrides"]["setup"]["census_parquet_path"] == (
        "census.parquet"
    )
    url = f"/api/workspaces/{workspace_id}/scenarios/{scenario['id']}"
    scenario_json = Path(tmp_path / "workspaces" / workspace_id / "scenarios")
    scenario_json = scenario_json / scenario["id"] / "scenario.json"
    before = json.loads(scenario_json.read_text())["config_overrides"]

    # Saving what the client was shown keeps the stored path.
    shown = client.get(url).json()["config_overrides"]
    assert client.put(url, json={"config_overrides": shown}).status_code == 200
    assert json.loads(scenario_json.read_text())["config_overrides"] == before

    # Picking a census in the workspace stores its location on disk.
    picked = client.put(
        url, json={"config_overrides": _census_config("data/census.parquet")}
    )
    assert picked.json()["config_overrides"]["setup"]["census_parquet_path"] == (
        "data/census.parquet"
    )
    stored = json.loads(scenario_json.read_text())["config_overrides"]
    assert stored["setup"]["census_parquet_path"] == str(census.resolve())
    overrides_yaml = yaml.safe_load(
        (scenario_json.parent / "overrides.yaml").read_text()
    )
    assert overrides_yaml["setup"]["census_parquet_path"] == str(census.resolve())

    merged = client.get(f"{url}/config")
    assert merged.json()["setup"]["census_parquet_path"] == "data/census.parquet"
    assert str(tmp_path) not in merged.text + picked.text
    listed = client.get(f"/api/workspaces/{workspace_id}/scenarios")
    assert str(tmp_path) not in listed.text


def test_copying_overrides_between_scenarios_keeps_the_census(
    client: TestClient, tmp_path: Path
) -> None:
    workspace_id, _ = _workspace(client, tmp_path)
    outside = str(tmp_path / "elsewhere" / "census.parquet")
    scenarios = f"/api/workspaces/{workspace_id}/scenarios"
    source = _legacy_scenario(client, tmp_path, workspace_id, outside, "Source")
    target = client.post(scenarios, json={"name": "Target"}).json()
    shown = source["config_overrides"]
    assert shown["setup"]["census_parquet_path"] == "census.parquet"

    # Studio's Copy from Scenario: the source's overrides saved into another.
    copied = client.put(f"{scenarios}/{target['id']}", json={"config_overrides": shown})
    created = client.post(scenarios, json={"name": "Copy", "config_overrides": shown})

    assert copied.status_code == 200 and created.status_code == 201
    for scenario_id in (target["id"], created.json()["id"]):
        scenario_json = tmp_path / "workspaces" / workspace_id / "scenarios"
        stored = json.loads((scenario_json / scenario_id / "scenario.json").read_text())
        assert stored["config_overrides"] == _census_config(outside)


def test_config_preview_shows_relative_census(
    client: TestClient, tmp_path: Path
) -> None:
    workspace_id, census = _workspace(client, tmp_path)
    url = f"/api/workspaces/{workspace_id}"
    base_config = client.get(url).json()["base_config"]
    base_config.update(_census_config(str(census)))
    assert client.put(url, json={"base_config": base_config}).status_code == 200

    preview = client.post(
        f"{url}/config-preview",
        json={"config": _census_config("data/census.parquet"), "target": "scenario"},
    )

    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["configuration"]["setup"]["census_parquet_path"] == (
        "data/census.parquet"
    )
    assert body["engine_variables"]["census_parquet_path"] == "data/census.parquet"
    assert str(tmp_path) not in preview.text
