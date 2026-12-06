"""Pack ids and run ids are checked before they name directories or files."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from planalign_backtest import BacktestError, BacktestOptions
from planalign_backtest.runner import _default_workdir, _fit_options
from planalign_core.path_ids import (
    PathIdError,
    child_dir,
    is_path_id,
    require_path_id,
    require_within,
)
from planalign_fit.apply import apply_pack, pack_workdir
from planalign_fit.pack import (
    PackError,
    PackManifest,
    ParameterPack,
    _fingerprint,
    _render_fragment,
    load_pack,
    write_pack,
)
from planalign_orchestrator.logger import ProductionLogger
from planalign_orchestrator.run_summary import RunSummaryGenerator

pytestmark = pytest.mark.fast

PRODUCT_IDS = [
    "fit-2023-2025-20261206T120000Z",  # planalign fit default
    "pack",  # Studio fit and backtest jobs
    "20261206_120000-1a2b3c4d",  # generated run id
    "test-pack",
    "fixed",
    "v1.2",
]
REJECTED_IDS = [
    "",
    ".",
    "..",
    "../outside",
    "a/b",
    "a\\b",
    "/abs",
    ".hidden",
    "a..b",
    "line\nbreak",
    "trailing\n",
    "has space",
    "x" * 65,
    None,
    7,
]
SEED = "config_seed.csv"


def _manifest(pack_id: str = "pack", **changes: object) -> PackManifest:
    manifest = PackManifest(
        pack_id=pack_id,
        fingerprint="",
        fit_date="2026-12-06T00:00:00+00:00",
        planalign_version="test",
        snapshot_years=[2024, 2025],
        sources=[],
        source_digest="digest",
        credibility_k=25.0,
        min_exposure=0.0,
        base_config="config.yaml",
        base_seeds="seeds",
    )
    return replace(manifest, **changes)  # type: ignore[arg-type]


def _pack(pack_id: str = "pack") -> ParameterPack:
    fragment = {"workforce": {"total_termination_rate": 0.1}}
    seeds = {SEED: "value\n2\n"}
    fingerprint = _fingerprint(fragment, seeds, "digest")
    return ParameterPack(
        manifest=_manifest(pack_id, fingerprint=fingerprint),
        config_fragment=fragment,
        seed_files=seeds,
    )


@pytest.fixture
def project(tmp_path: Path) -> dict[str, Path]:
    """A minimal dbt project and base config to apply a pack over."""
    dbt_root = tmp_path / "dbt"
    (dbt_root / "seeds").mkdir(parents=True)
    (dbt_root / "dbt_project.yml").write_text("name: t\n", encoding="utf-8")
    (dbt_root / "seeds" / SEED).write_text("value\n1\n", encoding="utf-8")
    config = tmp_path / "base.yaml"
    config.write_text("workforce:\n  total_termination_rate: 0.2\n", encoding="utf-8")
    pack_dir = write_pack(_pack(), tmp_path / "pack")
    return {"dbt_root": dbt_root, "config": config, "pack_dir": pack_dir}


class TestPathIdRule:
    @pytest.mark.parametrize("value", PRODUCT_IDS)
    def test_ids_the_product_generates_are_accepted(self, value: str) -> None:
        assert require_path_id(value, label="Id") == value

    @pytest.mark.parametrize("value", REJECTED_IDS)
    def test_ids_outside_the_rule_are_refused(self, value: object) -> None:
        assert not is_path_id(value)
        with pytest.raises(PathIdError, match="Id"):
            require_path_id(value, label="Id")

    def test_generated_ids_follow_the_rule(self) -> None:
        run_id = ProductionLogger.__new__(ProductionLogger)._generate_run_id()
        assert is_path_id(run_id)

    def test_child_dir_returns_the_unresolved_child(self, tmp_path: Path) -> None:
        assert child_dir(tmp_path, "pack", label="Id") == tmp_path / "pack"

    def test_paths_resolving_outside_the_base_are_refused(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()
        (base / "link").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
        with pytest.raises(PathIdError):
            require_within(base, base / "link")
        with pytest.raises(PathIdError):
            require_within(base, base)


class TestPackManifestId:
    def test_manifest_refuses_an_invalid_pack_id(self) -> None:
        with pytest.raises(PackError, match="Pack id"):
            _manifest("../outside")

    def test_loading_a_manifest_with_an_invalid_id_fails(self, tmp_path: Path) -> None:
        pack_dir = write_pack(_pack(), tmp_path / "pack")
        manifest_path = pack_dir / "manifest.json"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload["pack_id"] = "a/b"
        manifest_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(PackError, match="Corrupt manifest"):
            load_pack(pack_dir)

    def test_valid_pack_round_trips(self, tmp_path: Path) -> None:
        pack_dir = write_pack(_pack("fit-2024-2025-20261206T000000Z"), tmp_path / "p")
        assert load_pack(pack_dir).manifest.pack_id == "fit-2024-2025-20261206T000000Z"

    def test_fragment_header_values_stay_on_comment_lines(self) -> None:
        pack = _pack()
        pack = replace(pack, manifest=replace(pack.manifest, fit_date="d\nextra: 1"))
        parsed = yaml.safe_load(_render_fragment(pack))
        assert parsed == pack.config_fragment


class TestApplyPack:
    def test_applies_a_verified_pack(
        self, project: dict[str, Path], tmp_path: Path
    ) -> None:
        applied = apply_pack(
            project["pack_dir"],
            project["config"],
            workdir=tmp_path / "run",
            dbt_root=project["dbt_root"],
        )
        assert applied.fingerprint_verified
        seed = applied.dbt_project_dir / "seeds" / SEED
        assert seed.read_text(encoding="utf-8") == "value\n2\n"
        config = yaml.safe_load(applied.config_path.read_text(encoding="utf-8"))
        assert config["workforce"]["total_termination_rate"] == 0.1

    def test_default_workdir_is_named_by_pack_id(
        self, project: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("planalign_fit.apply.DEFAULT_WORKDIR", tmp_path / "packs")
        applied = apply_pack(
            project["pack_dir"], project["config"], dbt_root=project["dbt_root"]
        )
        assert applied.workdir == tmp_path / "packs" / "pack"

    def test_an_edited_pack_is_refused_by_default(
        self, project: dict[str, Path], tmp_path: Path
    ) -> None:
        (project["pack_dir"] / "seeds" / SEED).write_text("value\n9\n", "utf-8")
        with pytest.raises(PackError, match="recorded fingerprint"):
            apply_pack(
                project["pack_dir"],
                project["config"],
                workdir=tmp_path / "run",
                dbt_root=project["dbt_root"],
            )
        assert not (tmp_path / "run").exists()

    def test_an_edited_pack_applies_when_allowed(
        self, project: dict[str, Path], tmp_path: Path
    ) -> None:
        (project["pack_dir"] / "seeds" / SEED).write_text("value\n9\n", "utf-8")
        applied = apply_pack(
            project["pack_dir"],
            project["config"],
            workdir=tmp_path / "run",
            dbt_root=project["dbt_root"],
            allow_unverified=True,
        )
        assert not applied.fingerprint_verified

    def test_overlay_must_stay_inside_the_workdir(
        self, project: dict[str, Path], tmp_path: Path
    ) -> None:
        workdir = tmp_path / "run"
        workdir.mkdir()
        (tmp_path / "elsewhere").mkdir()
        (workdir / "dbt_project").symlink_to(tmp_path / "elsewhere")
        with pytest.raises(PackError, match="not inside"):
            apply_pack(
                project["pack_dir"],
                project["config"],
                workdir=workdir,
                dbt_root=project["dbt_root"],
            )
        assert list((tmp_path / "elsewhere").iterdir()) == []

    def test_pack_workdir_checks_id_and_location(self, tmp_path: Path) -> None:
        assert pack_workdir(tmp_path, "pack") == tmp_path / "pack"
        with pytest.raises(PackError):
            pack_workdir(tmp_path, "..")
        (tmp_path / "link").symlink_to(tmp_path.parent, target_is_directory=True)
        with pytest.raises(PackError):
            pack_workdir(tmp_path, "link")


class TestBacktestIds:
    def test_default_workdir_is_under_var_backtests(self) -> None:
        workdir = _default_workdir("pack")
        assert workdir.parent == Path("var/backtests")
        assert workdir.name.endswith("-pack")

    def test_default_workdir_refuses_an_invalid_id(self) -> None:
        with pytest.raises(BacktestError):
            _default_workdir("../outside")

    def test_pack_is_named_after_a_valid_output_directory(self) -> None:
        options = BacktestOptions(output=Path("var/param_packs/pack"))
        assert _fit_options(options, (2024, 2025)).pack_id == "pack"

    def test_other_output_names_keep_the_default_id(self) -> None:
        options = BacktestOptions(output=Path("var/My Backtest"))
        assert _fit_options(options, (2024, 2025)).pack_id is None


class TestRunSummaryId:
    def test_generator_refuses_an_invalid_run_id(self) -> None:
        with pytest.raises(PathIdError, match="Run id"):
            RunSummaryGenerator(run_id="../outside", logger=MagicMock())

    def test_artifacts_land_under_the_run_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "-1a2b3c4d"
        generator = RunSummaryGenerator(run_id=run_id, logger=MagicMock())
        generator._save_summary_artifacts({"run_metadata": {}})
        summary = tmp_path / "var" / "artifacts" / "runs" / run_id / "summary.json"
        assert json.loads(summary.read_text(encoding="utf-8")) == {"run_metadata": {}}
