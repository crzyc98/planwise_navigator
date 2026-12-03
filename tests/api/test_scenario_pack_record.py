"""A scenario's pack seeds reach a run only for a recorded, unchanged apply (#1352).

The run config carries the ``param_pack`` block exactly when the pack's seeds
are used.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from planalign_api.models.param_fit import JobInputs, ParamFitJob, ParamFitRequest
from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.services.param_fit.service import ParamFitError, ParamFitService
from planalign_api.services.scenario_pack import (
    PACK_CHANGED_MESSAGE,
    PACK_MISSING_MESSAGE,
    ScenarioPackError,
    apply_scenario_pack,
)
from planalign_api.services.scenario_service import ScenarioService
from planalign_api.services.simulation.run_execution import write_seeds
from planalign_api.services.simulation.service import SimulationService
from planalign_api.services.telemetry_service import get_telemetry_service
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.exceptions import ConfigurationError
from tests.fixtures.scenario_pack import record_applied_pack, write_scenario_pack

pytestmark = pytest.mark.fast

SEED = "config_termination_hazard_base.csv"
PACK_TEXT = (
    "base_rate_for_new_hire,level_discount_factor,min_level_discount_multiplier\n"
    "0.31,0.1,0.4\n"
)
STALE_BLOCK = {"pack_id": "from-the-overrides", "fingerprint": "old"}


def _config() -> dict[str, Any]:
    return {"param_pack": dict(STALE_BLOCK)}


def _scenario(tmp_path: Path) -> Path:
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    return scenario


def test_a_recorded_pack_is_used_and_stamped(tmp_path: Path) -> None:
    scenario = tmp_path / "scenario"
    seeds = write_scenario_pack(scenario, {SEED: PACK_TEXT})
    config = _config()

    assert apply_scenario_pack(config, scenario) == seeds
    assert config["param_pack"]["pack_id"] == "test-pack"
    write_seeds(config, tmp_path / "run", seeds)
    assert (tmp_path / "run" / "seeds" / SEED).read_text() == PACK_TEXT


def test_a_folder_without_a_record_is_ignored_and_the_block_removed(
    tmp_path: Path,
) -> None:
    scenario = tmp_path / "scenario"
    write_scenario_pack(scenario, {SEED: PACK_TEXT}, recorded=False)
    config = _config()

    assert apply_scenario_pack(config, scenario) is None
    assert "param_pack" not in config


def test_a_record_without_a_folder_warns_and_runs_on_shipped_seeds(
    tmp_path: Path,
) -> None:
    scenario = _scenario(tmp_path)
    record_applied_pack(scenario, "fingerprint")
    config = _config()
    warnings: list[str] = []

    assert apply_scenario_pack(config, scenario, warnings.append) is None
    assert "param_pack" not in config
    assert warnings == [PACK_MISSING_MESSAGE]


def test_no_record_and_no_folder_strips_the_block(tmp_path: Path) -> None:
    config = _config()
    assert apply_scenario_pack(config, _scenario(tmp_path)) is None
    assert "param_pack" not in config


def _changed_seed(seeds: Path) -> None:
    (seeds / SEED).write_text(PACK_TEXT.replace("0.31", "0.99"), encoding="utf-8")


def _added_seed(seeds: Path) -> None:
    (seeds / "config_age_bands.csv").write_text("band_id\n1\n", encoding="utf-8")


def _other_record(seeds: Path) -> None:
    record_applied_pack(seeds.parents[1], "another-fingerprint")


def _bad_yaml(seeds: Path) -> None:
    (seeds.parent / "parameters.yaml").write_text("a: [1, 2\n", encoding="utf-8")


def _non_utf8_seed(seeds: Path) -> None:
    (seeds / SEED).write_bytes(b"\xff\xfe\x00bad")


def _bad_manifest(seeds: Path) -> None:
    (seeds.parent / "manifest.json").write_text("{not json", encoding="utf-8")


def _linked_seed(seeds: Path) -> None:
    """Same bytes, so only the link itself differs from the applied pack."""
    outside = seeds.parents[2] / "outside.csv"
    outside.write_text(PACK_TEXT, encoding="utf-8")
    (seeds / SEED).unlink()
    (seeds / SEED).symlink_to(outside)


def _linked_folder(seeds: Path) -> None:
    outside = seeds.parents[2] / "outside-backtest"
    outside.mkdir()
    (seeds.parent / "backtest").symlink_to(outside, target_is_directory=True)


@pytest.mark.parametrize(
    "damage",
    [
        _changed_seed,
        _added_seed,
        _other_record,
        _bad_yaml,
        _non_utf8_seed,
        _bad_manifest,
        _linked_seed,
        _linked_folder,
    ],
    ids=[
        "changed",
        "added",
        "other-record",
        "bad-yaml",
        "non-utf8",
        "bad-manifest",
        "linked-seed",
        "linked-folder",
    ],
)
def test_a_changed_or_unreadable_pack_stops_the_run(tmp_path: Path, damage) -> None:
    scenario = tmp_path / "scenario"
    damage(write_scenario_pack(scenario, {SEED: PACK_TEXT}))

    with pytest.raises(ScenarioPackError) as caught:
        apply_scenario_pack(_config(), scenario)
    assert str(caught.value) == PACK_CHANGED_MESSAGE
    assert str(tmp_path) not in str(caught.value)


# -- run, ensemble and fit paths ---------------------------------------------


def _workspace(tmp_path: Path) -> tuple[WorkspaceStorage, str, str, Path]:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(
        WorkspaceCreate(name="w"),
        {"simulation": {"start_year": 2025, "end_year": 2025}},
    )
    scenario = storage.create_scenario(
        workspace.id,
        ScenarioCreate(name="s", config_overrides={"param_pack": STALE_BLOCK}),
    )
    assert scenario is not None
    return (
        storage,
        workspace.id,
        scenario.id,
        storage._scenario_path(workspace.id, scenario.id),
    )


def _record(scenario_dir: Path, fingerprint: str) -> None:
    record = json.loads((scenario_dir / "scenario.json").read_text())
    record["provenance"] = {"source": "param_pack", "pack_fingerprint": fingerprint}
    (scenario_dir / "scenario.json").write_text(json.dumps(record))


def _prepare(storage: WorkspaceStorage, ws: str, sc: str, run_id: str | None):
    run_dir = storage._scenario_path(ws, sc) / "runs" / "run"
    run_dir.mkdir(parents=True)
    config = storage.get_merged_config(ws, sc)
    assert config is not None
    with patch("planalign_api.services.simulation.service.validate_census"):
        SimulationService(storage)._prepare_simulation(ws, sc, config, run_dir, run_id)
    return yaml.safe_load((run_dir / "config.yaml").read_text())


def test_a_run_without_a_usable_pack_records_no_pack(tmp_path: Path) -> None:
    storage, ws, sc, _ = _workspace(tmp_path)
    written = _prepare(storage, ws, sc, None)
    assert "param_pack" not in written


def test_a_missing_pack_reaches_the_run_activity_feed(tmp_path: Path) -> None:
    storage, ws, sc, scenario_dir = _workspace(tmp_path)
    _record(scenario_dir, "fingerprint")
    get_telemetry_service().start_run(
        "run-pack", scenario_id=sc, start_year=2025, total_years=1
    )

    _prepare(storage, ws, sc, "run-pack")

    snapshot = get_telemetry_service().get_snapshot("run-pack")
    assert snapshot is not None
    assert [m.message for m in snapshot.milestones if m.kind == "warning"] == [
        PACK_MISSING_MESSAGE
    ]


def test_a_changed_pack_fails_the_run_with_a_configuration_error(
    tmp_path: Path,
) -> None:
    storage, ws, sc, scenario_dir = _workspace(tmp_path)
    _changed_seed(write_scenario_pack(scenario_dir, {SEED: PACK_TEXT}, recorded=False))
    _record(scenario_dir, "not-this-pack")

    with pytest.raises(ConfigurationError) as caught:
        _prepare(storage, ws, sc, None)
    assert caught.value.message == PACK_CHANGED_MESSAGE


def test_the_run_route_refuses_a_changed_pack_with_422(client_factory) -> None:
    client = client_factory(None)
    ws = client.post("/api/workspaces", json={"name": "W"}).json()["id"]
    sc = client.post(
        f"/api/workspaces/{ws}/scenarios", json={"name": "S", "config_overrides": {}}
    ).json()["id"]
    from planalign_api.config import get_settings

    scenario_dir = get_settings().workspaces_root / ws / "scenarios" / sc
    write_scenario_pack(scenario_dir, {SEED: PACK_TEXT}, recorded=False)
    _record(scenario_dir, "not-this-pack")

    response = client.post(f"/api/scenarios/{sc}/run")

    assert response.status_code == 422
    assert response.json()["detail"] == PACK_CHANGED_MESSAGE


def test_an_ensemble_refuses_a_changed_pack(tmp_path: Path) -> None:
    from planalign_api.services.ensemble_jobs.service import (
        EnsembleJobError,
        EnsembleJobService,
    )

    storage, ws, sc, scenario_dir = _workspace(tmp_path)
    write_scenario_pack(scenario_dir, {SEED: PACK_TEXT}, recorded=False)
    _record(scenario_dir, "not-this-pack")
    service = EnsembleJobService(storage)
    scenario = storage.get_scenario(ws, sc)
    assert scenario is not None
    config = service._config(scenario)
    job = service._new_job(scenario, service._estimate(scenario, config, 5))

    with patch("planalign_api.services.ensemble_jobs.service.validate_census"):
        with pytest.raises(EnsembleJobError) as caught:
            service._prepare_inputs(job, scenario, config)
    assert caught.value.status == 422


def _fit_job(ws: str, sc: str) -> ParamFitJob:
    return ParamFitJob(
        job_id="fit_pack",
        workspace_id=ws,
        mode="fit",
        status="queued",
        created_at=datetime.now(timezone.utc),
        request=ParamFitRequest(history_id="hist_1", base_scenario_id=sc),
        inputs=JobInputs(
            history_id="hist_1",
            source_digest="d",
            snapshots=[],
            base_scenario_id=sc,
            base_scenario_name="s",
            base_scenario_fingerprint="f",
        ),
    )


def test_fit_inputs_follow_the_same_pack_rules(tmp_path: Path) -> None:
    storage, ws, sc, scenario_dir = _workspace(tmp_path)
    service = ParamFitService(storage)
    scenario = storage.get_scenario(ws, sc)
    assert scenario is not None

    paths = service._prepare_inputs(
        _fit_job(ws, sc), storage.get_merged_config(ws, sc) or {}, scenario
    )
    assert "param_pack" not in yaml.safe_load(paths.base_config.read_text())

    write_scenario_pack(scenario_dir, {SEED: PACK_TEXT}, recorded=False)
    _record(scenario_dir, "not-this-pack")
    with pytest.raises(ParamFitError) as caught:
        service._prepare_inputs(
            _fit_job(ws, sc), storage.get_merged_config(ws, sc) or {}, scenario
        )
    assert caught.value.status == 422


def test_a_duplicate_keeps_the_applied_pack(tmp_path: Path) -> None:
    storage, ws, sc, scenario_dir = _workspace(tmp_path)
    seeds = write_scenario_pack(scenario_dir, {SEED: PACK_TEXT}, recorded=False)
    fingerprint = json.loads((seeds.parent / "manifest.json").read_text())[
        "fingerprint"
    ]
    _record(scenario_dir, fingerprint)

    copy = ScenarioService(storage).duplicate_scenario(ws, sc, "Copy")

    assert copy is not None
    assert copy.provenance == {"source": "param_pack", "pack_fingerprint": fingerprint}
    copy_dir = storage._scenario_path(ws, copy.id)
    config = storage.get_merged_config(ws, copy.id) or {}
    assert apply_scenario_pack(config, copy_dir) == copy_dir / "param_pack" / "seeds"
    assert config["param_pack"]["fingerprint"] == fingerprint


@pytest.mark.parametrize(
    "scorecard",
    [b"\xff\xfe not utf-8", b"[1, 2]", b'"text"', b'{"split": "x"}'],
    ids=["non-utf8", "list", "string", "bad-split"],
)
def test_an_unreadable_scorecard_is_left_out_by_the_check_and_the_run(
    tmp_path: Path, scorecard: bytes
) -> None:
    from planalign_api.services.scenario_pack import resolve_scenario_pack

    scenario = tmp_path / "scenario"
    seeds = write_scenario_pack(scenario, {SEED: PACK_TEXT})
    (seeds.parent / "backtest").mkdir()
    (seeds.parent / "backtest" / "scorecard.json").write_bytes(scorecard)
    config = _config()

    checked = resolve_scenario_pack(scenario)
    assert apply_scenario_pack(config, scenario) == seeds
    assert checked is not None and checked.block == config["param_pack"]
    assert "backtest" not in config["param_pack"]


def test_a_duplicate_refuses_a_pack_holding_a_link(tmp_path: Path) -> None:
    storage, ws, sc, scenario_dir = _workspace(tmp_path)
    seeds = write_scenario_pack(scenario_dir, {SEED: PACK_TEXT}, recorded=False)
    fingerprint = json.loads((seeds.parent / "manifest.json").read_text())[
        "fingerprint"
    ]
    _record(scenario_dir, fingerprint)
    _linked_seed(seeds)
    before = {s.id for s in storage.list_scenarios(ws)}

    with pytest.raises(ScenarioPackError):
        ScenarioService(storage).duplicate_scenario(ws, sc, "Copy")
    assert {s.id for s in storage.list_scenarios(ws)} == before
