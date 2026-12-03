"""A fit or backtest note reaches the CLI as one ``--notes=<text>`` token (#1352)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
import typer

from planalign_api.models.param_fit import ParamFitJob, ParamFitRequest
from planalign_api.services.param_fit.runner import JobPaths, build_cli_command
from planalign_cli.main import app

pytestmark = pytest.mark.fast

NOTES = ["--force", "-h", "plain text", "", "a=b --notes c"]


def _job(mode: str, notes: str) -> ParamFitJob:
    request = ParamFitRequest(
        history_id="h", base_scenario_id="s", mode=mode, notes=notes
    )
    return ParamFitJob.model_validate(
        {
            "job_id": "fit_x",
            "workspace_id": "ws",
            "mode": mode,
            "status": "queued",
            "created_at": datetime.now(timezone.utc),
            "request": request.model_dump(),
            "inputs": {
                "history_id": "h",
                "source_digest": "d",
                "snapshots": [],
                "base_scenario_id": "s",
                "base_scenario_name": "Base",
                "base_scenario_fingerprint": "f",
            },
        }
    )


def _paths(root: Path) -> JobPaths:
    for name in ("h", "s", "p", "w"):
        (root / name).mkdir()
    (root / "c.yaml").write_text("{}\n", encoding="utf-8")
    return JobPaths(
        history_files=root / "h",
        base_config=root / "c.yaml",
        seeds_dir=root / "s",
        pack_dir=root / "p",
        work_dir=root / "w",
    )


@pytest.mark.parametrize("mode", ["fit", "backtest"])
@pytest.mark.parametrize("notes", NOTES)
def test_notes_are_one_token_the_cli_reads_back(
    tmp_path: Path, mode: str, notes: str
) -> None:
    command = build_cli_command(_job(mode, notes), _paths(tmp_path))

    assert f"--notes={notes}" in command
    assert "--notes" not in command
    cli = typer.main.get_command(app)
    subcommand = cli.commands[mode]  # type: ignore[attr-defined]
    context = subcommand.make_context(mode, command[4:])
    assert context.params["notes"] == notes
    assert context.params.get("force", False) is False
