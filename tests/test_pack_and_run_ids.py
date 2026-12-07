"""Pack ids and run ids are checked before they name directories or files."""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from typer.testing import CliRunner

from planalign_backtest import BacktestError, BacktestOptions
from planalign_backtest.runner import _default_workdir, _fit_options
from planalign_cli.commands.analyze import report_filename
from planalign_cli.main import app
from planalign_core.path_ids import (
    PathIdError,
    child_path,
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
    comment_text,
    load_pack,
    pack_errors,
    verify_pack,
    write_pack,
)
from planalign_orchestrator.logger import ProductionLogger
from planalign_orchestrator.observability import ObservabilityManager
from planalign_orchestrator.run_summary import RunSummaryGenerator

pytestmark = pytest.mark.fast

PRODUCT_IDS = [
    "fit-2023-2025-20261206T120000Z",  # planalign fit default
    "pack",  # Studio fit and backtest jobs
    "20261206_120000-1a2b3c4d",  # generated run id
    "test-pack",
    "fixed",
    "v1.2",
    "connect",
    "COM10",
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
    "trailing.",
    "CON",
    "nul",
    "Com1",
    "lpt9.txt",
    "aux.tar.gz",
    None,
    7,
]
SEED = "config_seed.csv"
# parameters.yaml texts that load as YAML but cannot be fingerprinted exactly.
UNFINGERPRINTABLE_FRAGMENTS = [
    "start: 2025-01-01\n",
    "1: a\nb: c\n",
    "1: a\n",
    "rate: .nan\n",
]
needs_permissions = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for the current user",
)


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

    def test_child_path_returns_the_unresolved_child(self, tmp_path: Path) -> None:
        assert child_path(tmp_path, "pack", label="Id") == tmp_path / "pack"

    def test_paths_resolving_outside_the_base_are_refused(self, tmp_path: Path) -> None:
        base = tmp_path / "base"
        base.mkdir()
        (base / "link").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
        with pytest.raises(PathIdError):
            require_within(base, base / "link")
        with pytest.raises(PathIdError):
            require_within(base, base)

    def test_a_symlink_is_refused_even_when_it_points_inside(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "real").mkdir()
        (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
        with pytest.raises(PathIdError, match="symbolic link"):
            require_within(tmp_path, tmp_path / "alias")

    def test_a_path_that_cannot_be_resolved_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "a").symlink_to(tmp_path / "b")
        (tmp_path / "b").symlink_to(tmp_path / "a")
        with pytest.raises(PathIdError):
            require_within(tmp_path, tmp_path / "a" / "child")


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
        with pytest.raises(PackError) as raised:
            load_pack(pack_dir)
        message = str(raised.value)
        assert "Corrupt manifest" not in message
        assert "Pack id 'a/b' is not valid" in message
        assert "Re-run `planalign fit`" in message

    @pytest.mark.parametrize(
        ("relative", "content", "reason"),
        [
            (
                "parameters.yaml",
                b"a: [1, 2\n",
                "parameters.yaml cannot be read: it is not valid YAML",
            ),
            (
                f"seeds/{SEED}",
                b"value\n\xff\xfe\n",
                f"seeds/{SEED} cannot be read: it is not UTF-8 text",
            ),
        ],
    )
    def test_unreadable_pack_files_raise_pack_error(
        self, tmp_path: Path, relative: str, content: bytes, reason: str
    ) -> None:
        pack_dir = write_pack(_pack(), tmp_path / "pack")
        (pack_dir / relative).write_bytes(content)
        with pytest.raises(PackError) as raised:
            load_pack(pack_dir)
        assert reason in str(raised.value)
        assert str(tmp_path) not in str(raised.value)

    @pytest.mark.parametrize("text", UNFINGERPRINTABLE_FRAGMENTS)
    def test_a_fragment_that_cannot_be_fingerprinted_raises_pack_error(
        self, tmp_path: Path, text: str
    ) -> None:
        pack_dir = write_pack(_pack(), tmp_path / "pack")
        (pack_dir / "parameters.yaml").write_text(text, encoding="utf-8")
        with pytest.raises(PackError, match="must map text keys"):
            load_pack(pack_dir)

    def test_a_written_pack_still_verifies(self, tmp_path: Path) -> None:
        assert verify_pack(load_pack(write_pack(_pack(), tmp_path / "pack")))

    @pytest.mark.parametrize(
        ("field", "value"),
        [("snapshot_years", 5), ("fingerprint", 7), ("sources", [1])],
    )
    def test_manifest_fields_of_the_wrong_type_raise_pack_error(
        self, tmp_path: Path, field: str, value: object
    ) -> None:
        pack_dir = write_pack(_pack(), tmp_path / "pack")
        manifest_path = pack_dir / "manifest.json"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload[field] = value
        manifest_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(PackError, match="Corrupt manifest"):
            load_pack(pack_dir)

    @needs_permissions
    @pytest.mark.parametrize("folder", [".", "seeds"])
    def test_a_folder_without_access_raises_pack_error(
        self, tmp_path: Path, folder: str
    ) -> None:
        pack_dir = write_pack(_pack(), tmp_path / "pack")
        locked = pack_dir / folder
        locked.chmod(0o600)
        try:
            with pytest.raises(PackError, match="cannot be read"):
                load_pack(pack_dir)
        finally:
            locked.chmod(0o755)

    def test_a_fragment_that_is_not_a_mapping_raises_pack_error(
        self, tmp_path: Path
    ) -> None:
        pack_dir = write_pack(_pack(), tmp_path / "pack")
        (pack_dir / "parameters.yaml").write_text("- a\n- b\n", encoding="utf-8")
        with pytest.raises(PackError, match="must map text keys"):
            load_pack(pack_dir)

    def test_valid_pack_round_trips(self, tmp_path: Path) -> None:
        pack_dir = write_pack(_pack("fit-2024-2025-20261206T000000Z"), tmp_path / "p")
        assert load_pack(pack_dir).manifest.pack_id == "fit-2024-2025-20261206T000000Z"

    def test_fragment_header_values_stay_on_comment_lines(self) -> None:
        pack = _pack()
        fit_date = "d\nextra: 1\r\x00\x1b\x85\u2028\ufeff\ttab"
        pack = replace(pack, manifest=replace(pack.manifest, fit_date=fit_date))
        parsed = yaml.safe_load(_render_fragment(pack))
        assert parsed == pack.config_fragment

    def test_comment_text_keeps_printable_text_and_tabs(self) -> None:
        assert comment_text("a\tb\nc\x00d é") == "a\tb c d é"

    def test_write_pack_refuses_a_seed_name_outside_seeds(self, tmp_path: Path) -> None:
        pack = replace(_pack(), seed_files={"../outside.csv": "value\n1\n"})
        with pytest.raises(PackError, match="Seed file"):
            write_pack(pack, tmp_path / "pack")
        assert not (tmp_path / "pack").exists()
        assert not (tmp_path / "outside.csv").exists()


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
        with pytest.raises(PackError, match="symbolic link"):
            apply_pack(
                project["pack_dir"],
                project["config"],
                workdir=workdir,
                dbt_root=project["dbt_root"],
            )
        assert list((tmp_path / "elsewhere").iterdir()) == []
        assert not (workdir / "effective_config.yaml").exists()

    @pytest.mark.parametrize(
        "link", ["effective_config.yaml", "dbt_project/dbt_project.yml"]
    )
    def test_generated_files_are_not_written_through_symlinks(
        self, project: dict[str, Path], tmp_path: Path, link: str
    ) -> None:
        workdir = tmp_path / "run"
        (workdir / "dbt_project").mkdir(parents=True)
        target = tmp_path / "kept.txt"
        target.write_text("kept\n", encoding="utf-8")
        (workdir / link).symlink_to(target)
        with pytest.raises(PackError, match="symbolic link"):
            apply_pack(
                project["pack_dir"],
                project["config"],
                workdir=workdir,
                dbt_root=project["dbt_root"],
            )
        assert target.read_text(encoding="utf-8") == "kept\n"
        assert sorted(p.name for p in workdir.rglob("*")) == sorted(
            {"dbt_project", Path(link).name}
        )

    def test_a_symlinked_base_seed_is_read_through(
        self, project: dict[str, Path], tmp_path: Path
    ) -> None:
        shared = tmp_path / "shared.csv"
        shared.write_text("value\n1\n", encoding="utf-8")
        base_seed = project["dbt_root"] / "seeds" / SEED
        base_seed.unlink()
        base_seed.symlink_to(shared)
        applied = apply_pack(
            project["pack_dir"],
            project["config"],
            workdir=tmp_path / "run",
            dbt_root=project["dbt_root"],
        )
        overlay_seed = applied.dbt_project_dir / "seeds" / SEED
        assert not overlay_seed.is_symlink()
        assert overlay_seed.read_text(encoding="utf-8") == "value\n2\n"
        assert shared.read_text(encoding="utf-8") == "value\n1\n"

    def test_a_broken_link_in_the_base_seeds_raises_pack_error(
        self, project: dict[str, Path], tmp_path: Path
    ) -> None:
        (project["dbt_root"] / "seeds" / "other.csv").symlink_to(tmp_path / "gone")
        with pytest.raises(PackError, match="Base seed 'other.csv'"):
            apply_pack(
                project["pack_dir"],
                project["config"],
                workdir=tmp_path / "run",
                dbt_root=project["dbt_root"],
            )

    @pytest.mark.parametrize("text", ["- a\n", "a: [1\n"])
    def test_an_unusable_base_config_raises_pack_error(
        self, project: dict[str, Path], tmp_path: Path, text: str
    ) -> None:
        project["config"].write_text(text, encoding="utf-8")
        with pytest.raises(PackError, match="Base config"):
            apply_pack(
                project["pack_dir"],
                project["config"],
                workdir=tmp_path / "run",
                dbt_root=project["dbt_root"],
            )
        assert not (tmp_path / "run").exists()

    @needs_permissions
    def test_a_workdir_that_cannot_be_written_raises_pack_error(
        self, project: dict[str, Path], tmp_path: Path
    ) -> None:
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            with pytest.raises(PackError, match="Could not write the run inputs"):
                apply_pack(
                    project["pack_dir"],
                    project["config"],
                    workdir=locked / "run",
                    dbt_root=project["dbt_root"],
                )
        finally:
            locked.chmod(0o755)

    def test_a_seed_set_mismatch_leaves_nothing_behind(
        self, project: dict[str, Path], tmp_path: Path
    ) -> None:
        (project["dbt_root"] / "seeds" / SEED).unlink()
        with pytest.raises(PackError, match="no counterpart"):
            apply_pack(
                project["pack_dir"],
                project["config"],
                workdir=tmp_path / "run",
                dbt_root=project["dbt_root"],
            )
        assert not (tmp_path / "run").exists()

    def test_pack_workdir_checks_id_and_location(self, tmp_path: Path) -> None:
        assert pack_workdir(tmp_path, "pack") == tmp_path / "pack"
        with pytest.raises(PackError):
            pack_workdir(tmp_path, "..")
        (tmp_path / "link").symlink_to(tmp_path.parent, target_is_directory=True)
        with pytest.raises(PackError):
            pack_workdir(tmp_path, "link")


class TestPackErrorsBackstop:
    @pytest.mark.parametrize(
        "error", [OSError("disk"), ValueError("v"), TypeError("t")]
    )
    def test_file_and_data_errors_become_pack_errors_and_are_logged(
        self, error: Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="planalign_fit.pack"):
            with pytest.raises(PackError, match="while doing the thing") as raised:
                with pack_errors("doing the thing"):
                    raise error
        assert raised.value.__cause__ is error
        assert caplog.records[0].exc_info is not None

    def test_pack_errors_pass_through_unchanged(self) -> None:
        original = PackError("specific")
        with pytest.raises(PackError) as raised:
            with pack_errors("doing the thing"):
                raise original
        assert raised.value is original

    def test_other_errors_are_not_converted(self) -> None:
        with pytest.raises(KeyError):
            with pack_errors("doing the thing"):
                raise KeyError("bug")

    @needs_permissions
    def test_write_pack_reports_an_unwritable_destination(self, tmp_path: Path) -> None:
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            with pytest.raises(PackError, match="Could not write the pack"):
                write_pack(_pack(), locked / "pack")
        finally:
            locked.chmod(0o755)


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

    def test_artifacts_replace_a_symlink_instead_of_writing_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        run_id = "20261206_120000-1a2b3c4d"
        run_dir = tmp_path / "var" / "artifacts" / "runs" / run_id
        run_dir.mkdir(parents=True)
        target = tmp_path / "kept.txt"
        target.write_text("kept\n", encoding="utf-8")
        (run_dir / "summary.json").symlink_to(target)
        generator = RunSummaryGenerator(run_id=run_id, logger=MagicMock())
        generator._save_summary_artifacts({"run_metadata": {}})
        assert target.read_text(encoding="utf-8") == "kept\n"
        assert not (run_dir / "summary.json").is_symlink()
        assert json.loads((run_dir / "summary.json").read_text("utf-8")) == {
            "run_metadata": {}
        }

    def test_observability_refuses_an_invalid_run_id_before_logging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        with pytest.raises(PathIdError, match="Run id"):
            ObservabilityManager(run_id="../outside")
        assert not (tmp_path / "var").exists()


class TestCommands:
    def test_fit_refuses_an_invalid_pack_id_before_fitting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fit = MagicMock(side_effect=AssertionError("fit must not run"))
        monkeypatch.setattr("planalign_cli.commands.fit.fit_parameter_pack", fit)
        result = CliRunner().invoke(
            app, ["fit", str(tmp_path), "--pack-id", "../outside"]
        )
        assert result.exit_code == 2, result.output
        assert "--pack-id" in result.output
        fit.assert_not_called()

    def test_simulate_reports_an_unreadable_pack_cleanly(
        self, project: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "iso.duckdb"))
        (project["pack_dir"] / "parameters.yaml").write_text("a: [1, 2\n", "utf-8")
        result = CliRunner().invoke(
            app,
            [
                "simulate",
                "2025",
                "--params",
                str(project["pack_dir"]),
                "--config",
                str(project["config"]),
                "--database",
                str(tmp_path / "iso.duckdb"),
            ],
        )
        assert result.exit_code == 2, result.output
        assert "not valid YAML" in " ".join(result.output.split())
        assert result.exception is None or isinstance(result.exception, SystemExit)

    def test_simulate_reports_an_unfingerprintable_pack_cleanly(
        self, project: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "iso.duckdb"))
        (project["pack_dir"] / "parameters.yaml").write_text(
            "start: 2025-01-01\n", "utf-8"
        )
        result = CliRunner().invoke(
            app,
            [
                "simulate",
                "2025",
                "--params",
                str(project["pack_dir"]),
                "--config",
                str(project["config"]),
                "--database",
                str(tmp_path / "iso.duckdb"),
            ],
        )
        assert result.exit_code == 2, result.output
        assert "must map text keys" in " ".join(result.output.split())

    def test_simulate_refuses_an_edited_pack(
        self, project: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "iso.duckdb"))
        (project["pack_dir"] / "seeds" / SEED).write_text("value\n9\n", "utf-8")
        result = CliRunner().invoke(
            app,
            [
                "simulate",
                "2025",
                "--params",
                str(project["pack_dir"]),
                "--config",
                str(project["config"]),
                "--database",
                str(tmp_path / "iso.duckdb"),
            ],
        )
        assert result.exit_code != 0
        assert "planalign fit" in " ".join(result.output.split())
        assert not (tmp_path / "iso.duckdb").exists()

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("baseline", "baseline-analysis.html"),
            ("High growth / 2026", "High_growth___2026-analysis.html"),
            ("../../etc", "_.._etc-analysis.html"),
            ("..", "scenario-analysis.html"),
            ("", "scenario-analysis.html"),
            ("x" * 100, "x" * 64 + "-analysis.html"),
        ],
    )
    def test_report_file_name_is_one_plain_name(self, name: str, expected: str) -> None:
        path = report_filename(name, "html")
        assert path == Path(expected)
        assert path.parent == Path(".")
