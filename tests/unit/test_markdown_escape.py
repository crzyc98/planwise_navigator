"""Outside text cannot break or inject into the generated Markdown reports."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from planalign_backtest.report import render_markdown
from planalign_core.markdown import escape_markdown, markdown_code
from planalign_evidence.cross_models import ConfigDifference
from planalign_evidence.cross_render import render_cross_evidence_pack
from planalign_evidence.cross_service import build_cross_scenario_evidence_pack
from planalign_evidence.render import render_evidence_pack
from planalign_evidence.service import EvidenceTarget, build_evidence_pack
from planalign_fit.models import CellObservation, Unfittable
from planalign_fit.report import _cell_table, _unfittable_section, _warnings
from planalign_optimizer.models import OptimizerRun
from planalign_optimizer.report import write_report
from tests.fixtures.evidence_pack import create_evidence_scenario
from tests.test_backtest_report import _scorecard

pytestmark = [pytest.mark.fast]

HOSTILE = "a|b\n# Forged <script>alert(1)</script> `x` [l](u) **b** & c"


def _cells(row: str) -> int:
    """Table columns a GitHub renderer sees: pipes not escaped by a backslash."""
    return len(re.findall(r"(?<!\\)\|", row))


def _assert_inert(text: str) -> None:
    # A code span shows its text literally, so only text outside one can be HTML.
    assert "<script" not in re.sub(r"`[^`\n]*`", "", text)
    assert not any(line.startswith("# Forged") for line in text.splitlines())
    assert "\n# Forged" not in text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("scenario_id_1", "scenario_id_1"),
        ("Baseline 2025 - v1.2 (50%): a/b, c", "Baseline 2025 - v1.2 (50%): a/b, c"),
        ("< 25", "< 25"),
        ("a|b", "a\\|b"),
        ("x\r\ny\nz", "x y z"),
        ("`*[]\\", "\\`\\*\\[\\]\\\\"),
        ("<script>&", "&lt;script&gt;&amp;"),
        ("</b><!--", "&lt;/b&gt;&lt;!--"),
        (42, "42"),
    ],
)
def test_escape_markdown(value: object, expected: str) -> None:
    assert escape_markdown(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("scenario_id_1", "`scenario_id_1`"),
        ("a`b|c\nd", "`a'b\\|c d`"),
        ({"k": 1}, "`{'k': 1}`"),
    ],
)
def test_markdown_code(value: object, expected: str) -> None:
    assert markdown_code(value) == expected


def test_evidence_pack_escapes_scenario_name(tmp_path: Path) -> None:
    scenario = create_evidence_scenario(tmp_path)
    target = EvidenceTarget(
        scenario.database_path,
        scenario.result_store,
        scenario.scenario_id,
        scenario.run_id,
        scenario_name=HOSTILE,
    )
    text = render_evidence_pack(
        build_evidence_pack(target, "total_compensation", 2025, 2027)
    )
    _assert_inert(text)
    assert "- Scenario: a\\|b # Forged &lt;script&gt;" in text


def test_cross_evidence_pack_escapes_names_and_config(tmp_path: Path) -> None:
    a = create_evidence_scenario(tmp_path, scenario_id="scenario-a")
    b = create_evidence_scenario(tmp_path, scenario_id="scenario-b")
    targets = [
        EvidenceTarget(
            s.database_path, s.result_store, s.scenario_id, s.run_id, None, HOSTILE
        )
        for s in (a, b)
    ]
    pack = build_cross_scenario_evidence_pack(*targets, "total_compensation", 2025)
    diff = ConfigDifference(path="x|y", value_a=HOSTILE, value_b=None, status="only_a")
    pack = pack.model_copy(update={"config_differences": (diff,)})
    text = render_cross_evidence_pack(pack)
    _assert_inert(text)
    row = next(line for line in text.splitlines() if line.startswith("| `x"))
    assert _cells(row) == 5


def test_fit_report_escapes_band_labels_reasons_and_warnings() -> None:
    cell = CellObservation(HOSTILE, "< 2", 1, exposure=10.0, events=1.0)
    item = Unfittable(name="p|q", reason=HOSTILE, default_used={"a": "`b`"})
    run = SimpleNamespace(result=SimpleNamespace(warnings=[HOSTILE], unfittable=[item]))
    cells, unfittable = _cell_table([cell]), _unfittable_section(run)
    for text in (cells, unfittable, _warnings(run)):
        _assert_inert(text)
    assert _cells(cells.splitlines()[-1]) == 7
    assert "| < 2 |" in cells
    assert _cells(unfittable.splitlines()[-1]) == 4


def test_backtest_scorecard_escapes_pack_id_and_metric() -> None:
    scorecard = _scorecard()
    comparison = scorecard.comparisons[0].model_copy(update={"metric": HOSTILE})
    scorecard = scorecard.model_copy(
        update={
            "comparisons": (comparison,),
            "provenance": scorecard.provenance.model_copy(update={"pack_id": HOSTILE}),
        }
    )
    text = render_markdown(scorecard)
    _assert_inert(text)
    row = next(line for line in text.splitlines() if line.startswith("| `a"))
    assert _cells(row) == 7


def test_optimizer_report_escapes_candidate_ids(tmp_path: Path) -> None:
    run = OptimizerRun.model_construct(
        run_id=HOSTILE,
        max_runs=1,
        search_seed=1,
        candidates=(),
        ranked_feasible=(HOSTILE,),
        pareto_frontier=None,
        binding_infeasible_constraints=(HOSTILE,),
    )
    text = write_report(run, tmp_path).read_text(encoding="utf-8")
    _assert_inert(text)
    assert text.count("`") % 2 == 0
    assert "1. `a\\|b # Forged <script>alert(1)</script> 'x' [l](u) **b** & c`" in text
