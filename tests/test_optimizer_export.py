"""Optimizer export tests."""

from pathlib import Path

import pandas as pd
import pytest
from openpyxl import load_workbook

from planalign_optimizer.export import write_exports
from planalign_optimizer.models import (
    Candidate,
    DesignSpaceSpec,
    ObjectiveConstraintSpec,
    ObjectiveTerm,
    OptimizerRun,
)

pytestmark = pytest.mark.fast


def test_export_contains_every_status_and_conditional_pareto_sheet(
    tmp_path: Path,
) -> None:
    candidates = tuple(
        Candidate(candidate_id=f"candidate-{index:04d}", lever_values={}, status=status)
        for index, status in enumerate(
            ("feasible", "infeasible", "non_evaluable", "failed")
        )
    )
    run = OptimizerRun(
        run_id="run",
        design_space=DesignSpaceSpec(),
        objective_constraint_spec=ObjectiveConstraintSpec(
            objectives=(ObjectiveTerm(metric="active_headcount", direction="maximize"),)
        ),
        max_runs=4,
        search_seed=42,
        baseline_config_fingerprint="abc",
        candidates=candidates,
    )
    write_exports(run, tmp_path)
    assert len(pd.read_csv(tmp_path / "candidates.csv")) == 4
    assert pd.ExcelFile(tmp_path / "optimizer_results.xlsx").sheet_names == [
        "Candidates"
    ]

    two_objectives = run.model_copy(
        update={
            "objective_constraint_spec": ObjectiveConstraintSpec(
                objectives=(
                    ObjectiveTerm(metric="active_headcount", direction="maximize"),
                    ObjectiveTerm(metric="participation_rate", direction="maximize"),
                )
            ),
            "pareto_frontier": ("candidate-0000",),
        }
    )
    write_exports(two_objectives, tmp_path / "pareto")
    assert pd.ExcelFile(tmp_path / "pareto" / "optimizer_results.xlsx").sheet_names == [
        "Candidates",
        "Pareto Frontier",
    ]


def test_exported_text_stays_text_and_numbers_stay_numbers(tmp_path: Path) -> None:
    candidate = Candidate(
        candidate_id="=1+1",
        lever_values={"plan_style": " @A1", "match_rate": -0.5},
        db_path=Path("-runs/candidate.duckdb"),
        status="feasible",
        objective_values={"active_headcount": -5.0},
    )
    run = OptimizerRun(
        run_id="run",
        design_space=DesignSpaceSpec(),
        objective_constraint_spec=ObjectiveConstraintSpec(
            objectives=(
                ObjectiveTerm(metric="active_headcount", direction="maximize"),
                ObjectiveTerm(metric="participation_rate", direction="maximize"),
            )
        ),
        max_runs=1,
        search_seed=42,
        baseline_config_fingerprint="abc",
        candidates=(candidate,),
        pareto_frontier=("=1+1",),
    )
    write_exports(run, tmp_path)

    csv_row = pd.read_csv(tmp_path / "candidates.csv").iloc[0]
    assert csv_row["candidate_id"] == "'=1+1"
    assert csv_row["db_path"] == "'-runs/candidate.duckdb"
    assert csv_row["lever.plan_style"] == "' @A1"
    assert csv_row["lever.match_rate"] == -0.5
    assert csv_row["objective.active_headcount"] == -5.0

    book = load_workbook(tmp_path / "optimizer_results.xlsx")
    assert book.sheetnames == ["Candidates", "Pareto Frontier"]
    for sheet in book.worksheets:
        header = [cell.value for cell in sheet[1]]
        values = dict(zip(header, (cell for cell in sheet[2])))
        assert all(cell.data_type != "f" for row in sheet.iter_rows() for cell in row)
        assert values["candidate_id"].value == "=1+1"
        assert values["lever.plan_style"].value == " @A1"
        assert values["lever.match_rate"].value == -0.5
        assert values["objective.active_headcount"].value == -5
    book.close()
