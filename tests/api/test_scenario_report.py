"""Plan-design comparison report: assembly, anchor, missing results, API and CLI."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import duckdb
import pytest

from planalign_api import config as api_config
from planalign_api.models.scenario import Scenario, ScenarioCreate
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.services import report_service
from planalign_api.services.analytics_service import AnalyticsService
from planalign_api.services.report_render import (
    lead_lines,
    render_html,
    render_report,
    report_tables,
)
from planalign_api.services.report_service import (
    ReportAnchorError,
    ReportNotFoundError,
    ReportRequestError,
    build_scenario_report,
)
from planalign_api.services.vesting_evidence import VestingEvidenceError
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = [pytest.mark.fast]

ENDPOINT = "/api/workspaces/{ws}/scenarios/{sid}/report"

BASELINE_DESIGN = {
    "eligibility_months": 3,
    "auto_enroll": True,
    "auto_enroll_scope": "new_hires_only",
    "default_deferral_percent": 3.0,
    "auto_escalation": True,
    "escalation_mode": "automatic",
    "escalation_rate_percent": 1.0,
    "escalation_cap_percent": 10.0,
    "match_enabled": True,
    "match_status": "deferral_based",
    "match_tiers": [
        {"employee_min": 0.0, "employee_max": 0.03, "match_rate": 1.0},
        {"employee_min": 0.03, "employee_max": 0.05, "match_rate": 0.5},
    ],
    "match_cap_percent": 0.04,
    "match_min_hours_annual": 1000,
    "match_require_year_end_active": True,
    "core_enabled": True,
    "core_status": "flat",
    "core_contribution_rate_percent": 2.0,
}
RICHER_DESIGN = {
    **BASELINE_DESIGN,
    "eligibility_months": 0,
    "default_deferral_percent": 6.0,
    "match_tiers": [{"employee_min": 0.0, "employee_max": 0.06, "match_rate": 1.0}],
    "match_cap_percent": 0.06,
    "match_min_hours_annual": 0,
    "match_require_year_end_active": False,
    "core_enabled": False,
}
SWEEP_DESIGN = {**BASELINE_DESIGN, "auto_enroll_scope": "all_eligible"}

SNAPSHOT_DDL = """
    CREATE TABLE fct_workforce_snapshot (
        employee_id VARCHAR,
        simulation_year INTEGER,
        employment_status VARCHAR,
        termination_date DATE,
        employee_hire_date DATE,
        current_eligibility_status VARCHAR DEFAULT 'eligible',
        is_enrolled_flag BOOLEAN,
        prorated_annual_contributions DECIMAL(12, 2) DEFAULT 0,
        employer_match_amount DECIMAL(12, 2) DEFAULT 0,
        employer_core_amount DECIMAL(12, 2) DEFAULT 0,
        current_deferral_rate DECIMAL(6, 4) DEFAULT 0,
        effective_annual_deferral_rate DECIMAL(6, 4) DEFAULT 0,
        prorated_annual_compensation DECIMAL(12, 2) DEFAULT 0,
        participation_status_detail VARCHAR DEFAULT 'voluntary',
        has_deferral_escalations BOOLEAN DEFAULT FALSE,
        total_deferral_escalations INTEGER DEFAULT 0,
        total_escalation_amount DECIMAL(8, 4) DEFAULT 0,
        irs_limit_reached BOOLEAN DEFAULT FALSE
    );
    CREATE TABLE config_irs_limits (limit_year INTEGER, compensation_limit DECIMAL(12, 2));
    INSERT INTO config_irs_limits VALUES (2025, 350000), (2026, 360000);
    CREATE TABLE run_metadata (
        run_id VARCHAR, run_timestamp TIMESTAMP, run_type VARCHAR,
        config_fingerprint VARCHAR, random_seed INTEGER, full_reset BOOLEAN,
        planalign_version VARCHAR
    );
"""


def _build_db(
    path: Path, match_scale: float, run_id: str, years: tuple[int, ...] = (2025, 2026)
) -> None:
    """Three employees over 2025-2026; ``match_scale`` varies employer cost."""
    rows = [
        ("e1", 2025, True, 3000, 1500, 500, 0.06, 100000),
        ("e1", 2026, True, 3200, 1600, 520, 0.06, 104000),
        ("e2", 2025, False, 0, 0, 400, 0.0, 60000),
        ("e2", 2026, True, 1200, 600, 410, 0.03, 62000),
        ("e3", 2025, True, 25000, 9000, 4000, 0.05, 500000),
        ("e3", 2026, True, 26000, 9500, 4100, 0.05, 510000),
    ]
    conn = duckdb.connect(str(path))
    try:
        conn.execute(SNAPSHOT_DDL)
        for emp, year, enrolled, deferrals, match, core, rate, comp in rows:
            if year not in years:
                continue
            conn.execute(
                "INSERT INTO fct_workforce_snapshot (employee_id, simulation_year, "
                "employment_status, employee_hire_date, is_enrolled_flag, "
                "prorated_annual_contributions, employer_match_amount, "
                "employer_core_amount, current_deferral_rate, "
                "effective_annual_deferral_rate, prorated_annual_compensation) "
                "VALUES (?, ?, 'ACTIVE', DATE '2020-01-01', ?, ?, ?, ?, ?, ?, ?)",
                [
                    emp,
                    year,
                    enrolled,
                    deferrals,
                    match * match_scale,
                    core,
                    rate,
                    rate,
                    comp,
                ],
            )
        conn.execute(
            "INSERT INTO run_metadata VALUES (?, TIMESTAMP '2026-11-01 12:00:00', "
            "'simulation', 'abc123def456', 42, TRUE, '0.0.0')",
            [run_id],
        )
    finally:
        conn.close()


@dataclass
class Env:
    storage: WorkspaceStorage
    workspace_id: str
    baseline: Scenario
    richer: Scenario
    unrun: Scenario


@pytest.fixture
def env(tmp_path, monkeypatch) -> Env:
    settings = api_config.APISettings(workspaces_root=tmp_path / "workspaces")
    monkeypatch.setattr(api_config, "settings", settings)
    storage = WorkspaceStorage(settings.workspaces_root)
    workspace = storage.create_workspace(WorkspaceCreate(name="Client"), {})

    def scenario(name: str, design: dict) -> Scenario:
        created = storage.create_scenario(
            workspace.id,
            ScenarioCreate(name=name, config_overrides={"dc_plan": design}),
        )
        assert created is not None
        return created

    baseline = scenario("Baseline", BASELINE_DESIGN)
    richer = scenario("Richer Match", RICHER_DESIGN)
    unrun = scenario("Re-enroll All", SWEEP_DESIGN)
    for item, scale in ((baseline, 1.0), (richer, 1.5)):
        storage.update_scenario_status(workspace.id, item.id, "completed")
        _build_db(
            storage._scenario_path(workspace.id, item.id) / "simulation.duckdb",
            scale,
            f"run-{item.name}",
        )
    return Env(storage, workspace.id, baseline, richer, unrun)


def _comparison(env: Env, anchor: str | None = None):
    return build_scenario_report(
        env.storage,
        env.workspace_id,
        env.baseline.id,
        [env.richer.id, env.unrun.id],
        anchor=anchor,
    )


def test_figures_equal_analytics_service_and_differences_use_anchor(env):
    report = _comparison(env)
    analytics = {
        s.id: AnalyticsService(env.storage).get_dc_plan_analytics(
            env.workspace_id, s.id, s.name
        )
        for s in (env.baseline, env.richer)
    }
    by_id = {s.scenario_id: s for s in report.scenarios}
    for scenario_id, source in analytics.items():
        section = by_id[scenario_id]
        assert section.total_employer_cost == source.total_employer_cost
        assert (
            section.total_cost_pct_of_capped_pay
            == source.employer_cost_pct_of_capped_compensation
        )
        for year, expected in zip(section.years, source.contribution_by_year):
            assert year.employer_cost == expected.total_employer_cost
            assert (
                year.cost_pct_of_capped_pay
                == expected.employer_cost_pct_of_capped_compensation
            )
            assert year.participation_rate == expected.participation_rate
            assert year.average_deferral_rate == pytest.approx(
                expected.average_deferral_rate * 100
            )

    base, richer = analytics[env.baseline.id], analytics[env.richer.id]
    section = by_id[env.richer.id]
    assert report.anchor_scenario_id == env.baseline.id
    assert section.total_difference_from_anchor == pytest.approx(
        richer.total_employer_cost - base.total_employer_cost
    )
    assert [y.difference_from_anchor for y in section.years] == pytest.approx(
        [
            r.total_employer_cost - b.total_employer_cost
            for r, b in zip(richer.contribution_by_year, base.contribution_by_year)
        ]
    )
    assert by_id[env.baseline.id].total_difference_from_anchor is None


def test_designs_are_stated_in_plain_words(env):
    designs = {s.name: s.design for s in _comparison(env).scenarios}

    baseline = designs["Baseline"]
    assert baseline.eligibility == "Eligible to defer after 3 months of service."
    assert baseline.auto_enrollment == (
        "In the first plan year, eligible employees hired on or after 2020-01-01 "
        "(the engine default) who are not yet enrolled are auto-enrolled at 3% of "
        "pay; after that, the same hire date applies, but only to employees hired "
        "or first eligible that year. Employees may opt out."
    )
    assert baseline.escalation == "Deferrals rise 1% a year, up to 10% of pay."
    assert baseline.match == (
        "100% of the first 3%, then 50% of the next 2% deferred (up to 4% of pay). "
        "Requires 1,000 hours in the year and employment on the last day of the year."
    )
    assert baseline.core == "2% of pay, whether or not the employee defers."

    richer = designs["Richer Match"]
    assert richer.eligibility == "Eligible to defer immediately on hire."
    assert richer.match == "100% of the first 6% deferred (up to 6% of pay)."
    assert richer.core == "No core contribution."
    assert designs["Re-enroll All"].auto_enrollment == (
        "Eligible employees hired on or after 2020-01-01 (the engine default) who "
        "are not yet enrolled are auto-enrolled at 3% of pay and may opt out."
    )


def test_missing_result_is_named_not_dropped(env):
    report = _comparison(env)
    unrun = next(s for s in report.scenarios if s.scenario_id == env.unrun.id)

    assert unrun.missing_reason == "Not run yet."
    assert unrun.years == [] and unrun.total_employer_cost is None
    html = render_html(report)
    assert "Not included (no usable result)" in html
    assert "Re-enroll All: Not run yet." in html
    assert "Re-enroll All (no result)" in html
    assert "$0" not in html


def test_lead_states_designs_and_cost_difference_first(env):
    report = _comparison(env)
    lead = lead_lines(report)
    assert lead[0] == (
        "3 plan designs compared over 2025–2026. "
        "Differences are measured against Baseline."
    )
    assert lead[2].startswith("Richer Match: $")
    assert "more than Baseline (+" in lead[2]
    titles = [t.title for t in report_tables(report)]
    assert titles[:3] == [
        "Plan designs",
        "Employer cost, 2025–2026",
        "Employer cost by year",
    ]
    assert "Difference from Baseline by year" in titles
    html = render_html(report)
    assert html.index("Plan designs") < html.index("Employer cost by year")
    assert html.index("Notes") < html.index("Appendix: provenance")
    assert "401(a)(17)" in html and "gross of forfeitures" in html


def test_anchor_parameter_changes_the_reference(env):
    report = _comparison(env, anchor="Richer Match")
    by_id = {s.scenario_id: s for s in report.scenarios}

    assert report.anchor_scenario_id == env.richer.id
    assert by_id[env.richer.id].total_difference_from_anchor is None
    assert by_id[env.baseline.id].total_difference_from_anchor < 0
    assert "less than Richer Match" in " ".join(lead_lines(report))


def test_invalid_anchor_and_too_many_scenarios_are_request_errors(env):
    with pytest.raises(ReportAnchorError, match="not one of the selected"):
        _comparison(env, anchor="Nonexistent")
    with pytest.raises(ReportRequestError, match="at most 6"):
        build_scenario_report(
            env.storage,
            env.workspace_id,
            env.baseline.id,
            [_extra(env, n).id for n in range(6)],
        )


def _extra(env: Env, index: int) -> Scenario:
    created = env.storage.create_scenario(
        env.workspace_id, ScenarioCreate(name=f"Extra {index}")
    )
    assert created is not None
    return created


def test_single_scenario_report_has_no_comparison_sections(env):
    report = build_scenario_report(env.storage, env.workspace_id, env.baseline.id)

    assert not report.is_comparison
    assert report.title == "Plan design and employer cost: Baseline"
    assert report.note("difference") is None
    html = render_html(report)
    assert "Difference from" not in html
    assert "(anchor)" not in html
    assert "Baseline: $" in html


def test_report_with_no_usable_result_is_not_found(env):
    with pytest.raises(ReportNotFoundError, match="Re-enroll All: Not run yet"):
        build_scenario_report(env.storage, env.workspace_id, env.unrun.id)


def test_pptx_carries_designs_costs_and_differences(env, tmp_path):
    pptx = pytest.importorskip("pptx")
    output = render_report(_comparison(env), tmp_path / "r.pptx", "pptx")
    shapes = [
        s for slide in pptx.Presentation(str(output)).slides for s in slide.shapes
    ]
    text = "\n".join(s.text_frame.text for s in shapes if s.has_text_frame)
    cells = {
        cell.text
        for s in shapes
        if s.has_table
        for row in s.table.rows
        for cell in row.cells
    }
    assert {"Baseline (anchor)", "Re-enroll All (no result)"} <= cells
    assert any(c.startswith("100% of the first 6% deferred") for c in cells)
    assert "Difference from Baseline by year" in text
    assert "Re-enroll All: Not run yet." in text
    assert any(s.has_chart for s in shapes)


def test_route_accepts_anchor_and_rejects_invalid_one(env):
    from fastapi.testclient import TestClient

    from planalign_api.main import create_app

    client = TestClient(create_app())
    url = ENDPOINT.format(ws=env.workspace_id, sid=env.baseline.id)
    compare = f"{env.richer.id},{env.unrun.id}"

    ok = client.get(
        url, params={"format": "html", "compare": compare, "anchor": env.richer.id}
    )
    assert ok.status_code == 200
    assert "Differences are measured against Richer Match." in ok.text
    assert "Re-enroll All: Not run yet." in ok.text

    bad = client.get(url, params={"format": "html", "compare": compare, "anchor": "x"})
    assert bad.status_code == 400
    assert "not one of the selected scenarios" in bad.json()["detail"]


def test_cli_report_accepts_anchor(env, tmp_path):
    from typer.testing import CliRunner

    from planalign_cli.main import app

    output = tmp_path / "cli.html"
    args = [
        "report",
        env.baseline.id,
        "--workspace",
        env.workspace_id,
        "--compare",
        env.richer.id,
        "--format",
        "html",
        "--output",
        str(output),
    ]
    result = CliRunner().invoke(app, [*args, "--anchor", "Richer Match"])
    assert result.exit_code == 0, result.output
    assert "Differences are measured against Richer Match." in output.read_text()

    bad = CliRunner().invoke(app, [*args, "--anchor", "nope"])
    assert bad.exit_code != 0
    assert "not one of the selected" in bad.output


def test_missing_anchor_leaves_differences_unavailable(env):
    report = _comparison(env, anchor=env.unrun.id)

    assert all(s.total_difference_from_anchor is None for s in report.scenarios)
    assert any(w.code == "anchor_unavailable" for w in report.warnings)
    assert "difference from Re-enroll All unavailable" in " ".join(lead_lines(report))
    assert "Difference from Re-enroll All by year" not in render_html(report)


def test_design_without_dc_plan_is_not_recorded_rather_than_assumed():
    from planalign_api.services.report_design import NOT_RECORDED, describe_plan_design

    design = describe_plan_design({"employer_match": {"active_formula": "simple"}})
    assert design.match == NOT_RECORDED and design.core == NOT_RECORDED
    partial = describe_plan_design({"dc_plan": {"match_enabled": False}})
    assert partial.match == "No employer match."
    assert partial.eligibility == NOT_RECORDED


# --------------------------------------------------------------------------
# Result selection, single resolve, saved config, horizons, templates
# --------------------------------------------------------------------------
def test_never_run_scenario_does_not_borrow_a_workspace_database(env):
    """A legacy workspace-level DB is not a never-run scenario's result."""
    _build_db(
        env.storage._workspace_path(env.workspace_id) / "simulation.duckdb",
        9.0,
        "run-shared",
    )
    report = _comparison(env)
    unrun = next(s for s in report.scenarios if s.scenario_id == env.unrun.id)

    assert unrun.missing_reason == "Not run yet."
    assert unrun.total_employer_cost is None
    assert all(p.scenario_id != env.unrun.id for p in report.provenance)


def test_each_scenario_is_resolved_once_and_full_analytics_are_not_run(
    env, monkeypatch
):
    from planalign_api.services.database_path_resolver import DatabasePathResolver

    calls: list[str] = []
    original = DatabasePathResolver.resolve

    def counting(self, workspace_id, scenario_id, **kwargs):
        calls.append(scenario_id)
        return original(self, workspace_id, scenario_id, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError("the report must not re-resolve via full analytics")

    monkeypatch.setattr(DatabasePathResolver, "resolve", counting)
    monkeypatch.setattr(AnalyticsService, "get_dc_plan_analytics", forbidden)
    report = _comparison(env)

    assert sorted(calls) == sorted([env.baseline.id, env.richer.id, env.unrun.id])
    assert report.anchor.total_employer_cost is not None


def test_unreadable_saved_config_is_flagged_not_silently_replaced(
    env, monkeypatch, tmp_path
):
    from planalign_api.services.database_path_resolver import DatabasePathResolver

    broken = tmp_path / "config.yaml"
    broken.write_text("dc_plan: [unclosed\n", encoding="utf-8")
    original = DatabasePathResolver.resolve

    def with_broken_config(self, workspace_id, scenario_id, **kwargs):
        resolved = original(self, workspace_id, scenario_id, **kwargs)
        if scenario_id != env.baseline.id:
            return resolved
        return resolved.model_copy(update={"config_path": broken})

    monkeypatch.setattr(DatabasePathResolver, "resolve", with_broken_config)
    report = _comparison(env)
    baseline = report.anchor

    assert baseline.available and baseline.design_from_current_config
    assert baseline.design.eligibility == "Eligible to defer after 3 months of service."
    warning = next(w for w in report.warnings if w.code == "saved_config_unreadable")
    assert warning.message.startswith("Baseline: the configuration saved")
    assert "current configuration" in warning.message
    note = report.definitions[report.note("design") - 1].text
    assert "For Baseline, the configuration saved with the result could not" in note
    richer = next(s for s in report.scenarios if s.scenario_id == env.richer.id)
    assert not richer.design_from_current_config


def test_different_horizons_are_labelled_and_totals_not_compared(env):
    """Anchor 2025-2026 vs a 2025-only comparison: no cross-horizon total."""
    database = (
        env.storage._scenario_path(env.workspace_id, env.richer.id)
        / "simulation.duckdb"
    )
    database.unlink()  # replace the fixture's two-year result with a one-year one
    _build_db(database, 1.5, "run-short", years=(2025,))
    report = build_scenario_report(
        env.storage, env.workspace_id, env.baseline.id, [env.richer.id]
    )
    richer = next(s for s in report.scenarios if s.scenario_id == env.richer.id)

    assert [y.year for y in richer.years] == [2025]
    assert richer.total_difference_from_anchor is None
    assert richer.years[0].difference_from_anchor is not None
    assert any(w.code == "year_mismatch" for w in report.warnings)

    lead = lead_lines(report)
    assert "though not every scenario covers every year" in lead[0]
    assert lead[1].startswith("Baseline: $") and " over 2025–2026 " in lead[1]
    assert " over 2025; it covers different years from Baseline" in lead[2]

    summary = next(t for t in report_tables(report) if t.key == "summary")
    assert summary.title == "Employer cost"
    assert "Participation (final year)" in summary.header
    assert [row[0] for row in summary.rows] == [
        "Baseline (anchor) (2025–2026)",
        "Richer Match (2025)",
    ]
    assert summary.rows[1][2] == "—"  # no total difference across horizons
    by_year = next(t for t in report_tables(report) if t.key == "employer-cost")
    assert by_year.rows[1] == ["2026", by_year.rows[1][1], "—"]


def test_same_horizon_summary_keeps_the_year_label(env):
    summary = next(t for t in report_tables(_comparison(env)) if t.key == "summary")
    assert summary.title == "Employer cost, 2025–2026"
    assert "Participation (2026)" in summary.header
    assert summary.rows[0][0] == "Baseline (anchor)"


def test_template_without_body_placeholder_is_rejected(env, tmp_path):
    from typer.testing import CliRunner

    from planalign_api.services.report_render import ReportTemplateError
    from planalign_cli.main import app

    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "report.html").write_text(
        "<h1>{{ title }}</h1>{{ rows }}{{ charts }}", encoding="utf-8"
    )
    report = _comparison(env)
    with pytest.raises(ReportTemplateError, match=r"\{\{ body \}\}"):
        render_html(report, templates)
    with pytest.raises(ReportTemplateError, match="Cannot read report template"):
        render_html(report, tmp_path / "missing")

    result = CliRunner().invoke(
        app,
        [
            "report",
            env.baseline.id,
            "--workspace",
            env.workspace_id,
            "--format",
            "html",
            "--output",
            str(tmp_path / "out.html"),
            "--template-dir",
            str(templates),
        ],
    )
    assert result.exit_code == 2, result.output
    assert "{{ body }}" in result.output
    assert not (tmp_path / "out.html").exists()

    (templates / "report.html").write_text(
        "<h1>{{ title }}</h1>{{ body }}<p>{{ trace }}</p>", encoding="utf-8"
    )
    assert "Plan designs" in render_html(report, templates)


def test_html_report_escapes_markup_and_does_not_reexpand_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from planalign_api.main import create_app
    from planalign_api.models.report import ReportWarning

    settings = api_config.APISettings(workspaces_root=tmp_path / "workspaces")
    monkeypatch.setattr(api_config, "settings", settings)
    storage = WorkspaceStorage(settings.workspaces_root)

    ws_name = 'Acme & "Co" <script>alert("ws")</script>'
    sc_name = 'Plan & "A" <script>alert("sc")</script> {{ body }} {{ trace }}'
    workspace = storage.create_workspace(WorkspaceCreate(name=ws_name), {})
    scenario = storage.create_scenario(
        workspace.id,
        ScenarioCreate(name=sc_name, config_overrides={"dc_plan": BASELINE_DESIGN}),
    )
    assert scenario is not None
    storage.update_scenario_status(workspace.id, scenario.id, "completed")
    _build_db(
        storage._scenario_path(workspace.id, scenario.id) / "simulation.duckdb",
        1.0,
        "run-escape-test",
    )

    report = build_scenario_report(storage, workspace.id, scenario.id)
    report.warnings.append(
        ReportWarning(
            code="custom_warning",
            message='Check "Q&A" <script>alert("warn")</script> {{ trace }}',
            severity="warning",
        )
    )
    html = render_html(report)

    assert "<script>" not in html
    assert "</script>" not in html
    expected_sc = (
        "Plan &amp; &quot;A&quot; &lt;script&gt;alert(&quot;sc&quot;)&lt;/script&gt; "
        "{{ body }} {{ trace }}"
    )
    assert f"<title>Plan design and employer cost: {expected_sc}</title>" in html
    assert f"<h1>Plan design and employer cost: {expected_sc}</h1>" in html
    assert (
        "Check &quot;Q&amp;A&quot; &lt;script&gt;alert(&quot;warn&quot;)&lt;/script&gt; "
        "{{ trace }}"
    ) in html
    # Normal generated report structure renders without double-escaping.
    assert "<h2>Plan designs<sup>1</sup></h2>" in html
    assert "<h2>Appendix: provenance</h2>" in html
    assert "data:image/png;base64," in html

    client = TestClient(create_app())
    resp = client.get(
        ENDPOINT.format(ws=workspace.id, sid=scenario.id), params={"format": "html"}
    )
    assert resp.status_code == 200
    assert "<script>" not in resp.text
    assert expected_sc in resp.text


def test_report_options_honors_effective_year_and_net_forfeitures(
    env: Env, tmp_path: Path
) -> None:
    from fastapi.testclient import TestClient

    from planalign_api.main import create_app
    from planalign_api.services.report_service import ReportOptions

    # Effective year 2026 splices 2025 from the baseline anchor into richer.
    spliced = build_scenario_report(
        env.storage,
        env.workspace_id,
        env.baseline.id,
        [env.richer.id],
        anchor=env.baseline.id,
        options=ReportOptions(effective_year=2026),
    )
    anchor_2025 = next(y for y in spliced.anchor.years if y.year == 2025)
    richer_sec = next(s for s in spliced.scenarios if s.scenario_id == env.richer.id)
    richer_2025 = next(y for y in richer_sec.years if y.year == 2025)
    assert richer_2025.employer_cost == anchor_2025.employer_cost
    assert richer_2025.difference_from_anchor == 0.0

    # Baseline behavior and modeling inputs are populated from the anchor snapshot.
    assert spliced.baseline_behavior is not None
    assert spliced.baseline_behavior.reference_year == 2025
    assert spliced.modeling_inputs is not None
    assert spliced.modeling_inputs.total_headcount == 3

    # Mutually exclusive options are rejected with 400 over the API.
    client = TestClient(create_app())
    bad = client.get(
        ENDPOINT.format(ws=env.workspace_id, sid=env.baseline.id),
        params={
            "format": "pptx",
            "compare": env.richer.id,
            "cost_view": "net",
            "effective_year": 2026,
        },
    )
    assert bad.status_code == 400

    # Subtitle and include_appendix=false round-trip through the PPTX endpoint.
    pptx = pytest.importorskip("pptx")
    ok = client.get(
        ENDPOINT.format(ws=env.workspace_id, sid=env.baseline.id),
        params={
            "format": "pptx",
            "compare": env.richer.id,
            "subtitle": "Annual Plan Review",
            "include_appendix": "false",
        },
    )
    assert ok.status_code == 200
    out = tmp_path / "exec.pptx"
    out.write_bytes(ok.content)
    deck = pptx.Presentation(str(out))
    titles = [
        next(s.text_frame.text for s in slide.shapes if s.name == "title")
        for slide in deck.slides
    ]
    assert "Plan Design Costs" in titles
    assert "Appendix: provenance" not in titles


def test_net_of_forfeitures_report_computes_offsets_and_renders_slides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from planalign_api.main import create_app
    from planalign_api.services.report_service import ReportOptions

    pptx = pytest.importorskip("pptx")
    settings = api_config.APISettings(workspaces_root=tmp_path / "workspaces")
    monkeypatch.setattr(api_config, "settings", settings)
    storage = WorkspaceStorage(settings.workspaces_root)
    ws = storage.create_workspace(WorkspaceCreate(name="ForfeitureTest"), {})
    sc = storage.create_scenario(
        ws.id,
        ScenarioCreate(name="Baseline", config_overrides={"dc_plan": BASELINE_DESIGN}),
    )
    assert sc is not None
    storage.update_scenario_status(ws.id, sc.id, "completed")
    db_path = storage._scenario_path(ws.id, sc.id) / "simulation.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("""
            CREATE TABLE fct_workforce_snapshot (
                employee_id VARCHAR,
                simulation_year INTEGER,
                employment_status VARCHAR,
                termination_date DATE,
                employee_hire_date DATE,
                current_tenure DOUBLE,
                tenure_band VARCHAR DEFAULT '1-3 years',
                annual_hours_worked DOUBLE DEFAULT 2080,
                current_eligibility_status VARCHAR DEFAULT 'eligible',
                is_enrolled_flag BOOLEAN,
                prorated_annual_contributions DECIMAL(12, 2) DEFAULT 0,
                employer_match_amount DECIMAL(12, 2) DEFAULT 0,
                employer_core_amount DECIMAL(12, 2) DEFAULT 0,
                total_employer_contributions DECIMAL(12, 2) DEFAULT 0,
                current_deferral_rate DECIMAL(6, 4) DEFAULT 0,
                effective_annual_deferral_rate DECIMAL(6, 4) DEFAULT 0,
                prorated_annual_compensation DECIMAL(12, 2) DEFAULT 0,
                participation_status_detail VARCHAR DEFAULT 'voluntary',
                has_deferral_escalations BOOLEAN DEFAULT FALSE,
                total_deferral_escalations INTEGER DEFAULT 0,
                total_escalation_amount DECIMAL(8, 4) DEFAULT 0,
                irs_limit_reached BOOLEAN DEFAULT FALSE
            );
            CREATE TABLE config_irs_limits (limit_year INTEGER, compensation_limit DECIMAL(12, 2));
            INSERT INTO config_irs_limits VALUES (2025, 350000), (2026, 360000), (2027, 370000);
            CREATE TABLE run_metadata (
                run_id VARCHAR, run_timestamp TIMESTAMP, run_type VARCHAR,
                config_fingerprint VARCHAR, random_seed INTEGER, full_reset BOOLEAN,
                planalign_version VARCHAR
            );
            INSERT INTO run_metadata VALUES (
                'run-forf', TIMESTAMP '2026-11-01 12:00:00',
                'simulation', 'abc123def456', 42, TRUE, '0.0.0'
            );
            INSERT INTO fct_workforce_snapshot (
                employee_id, simulation_year, employment_status, termination_date,
                employee_hire_date, current_tenure, is_enrolled_flag,
                prorated_annual_contributions, employer_match_amount, employer_core_amount,
                total_employer_contributions, current_deferral_rate,
                effective_annual_deferral_rate, prorated_annual_compensation
            ) VALUES
                ('e1', 2025, 'ACTIVE', NULL, DATE '2024-06-01', 1.0, TRUE, 3000, 1500, 500, 2000, 0.06, 0.06, 100000),
                ('e1', 2026, 'TERMINATED', DATE '2026-06-01', DATE '2024-06-01', 2.0, TRUE, 1500, 750, 250, 1000, 0.06, 0.06, 50000),
                ('e2', 2025, 'ACTIVE', NULL, DATE '2020-01-01', 5.0, TRUE, 4000, 2000, 1000, 3000, 0.06, 0.06, 100000),
                ('e2', 2026, 'ACTIVE', NULL, DATE '2020-01-01', 6.0, TRUE, 4200, 2100, 1050, 3150, 0.06, 0.06, 105000),
                ('e2', 2027, 'ACTIVE', NULL, DATE '2020-01-01', 7.0, TRUE, 4400, 2200, 1100, 3300, 0.06, 0.06, 110000);
            """)
    finally:
        conn.close()

    report = build_scenario_report(
        storage,
        ws.id,
        sc.id,
        options=ReportOptions(
            cost_view="net",
            vesting_schedule="cliff_3_year",
            forfeiture_policy="offset_employer_contributions",
        ),
    )
    by_year = {yr.year: yr for yr in report.anchor.years}
    assert by_year[2027].forfeiture_offset is not None
    assert by_year[2027].forfeiture_offset > 0
    assert by_year[2027].net_employer_cost is not None
    assert by_year[2027].net_employer_cost < (by_year[2027].employer_cost or 0)

    response = TestClient(create_app()).get(
        ENDPOINT.format(ws=ws.id, sid=sc.id),
        params={
            "format": "pptx",
            "cost_view": "net",
            "vesting_schedule": "cliff_3_year",
            "forfeiture_policy": "offset_employer_contributions",
        },
    )
    assert response.status_code == 200
    out = tmp_path / "net.pptx"
    out.write_bytes(response.content)
    deck = pptx.Presentation(str(out))
    titles = [
        next(s.text_frame.text for s in slide.shapes if s.name == "title")
        for slide in deck.slides
    ]
    assert "Forfeiture Offsets by Year" in titles
    assert "Net Cost Impact Summary" in titles


def test_modeling_inputs_reads_real_engine_config_keys_and_cohort_predicate() -> None:
    from planalign_api.models.report import ReportScenario, ReportYear
    from planalign_api.services.report_service import _store_scenario_forfeitures
    from planalign_api.services.report_snapshot_metrics import (
        ForfeitureYearOffset,
        _cohort_sql,
        _config_assumptions,
    )

    growth, comp_growth, term_rate = _config_assumptions(
        {
            "simulation": {"target_growth_rate": 0.03},
            "workforce": {"total_termination_rate": 0.12},
            "compensation": {"merit_budget": 0.035, "cola_rate": 0.02},
        }
    )
    assert (growth, comp_growth, term_rate) == (3.0, 5.5, 12.0)
    # raise_budget overrides merit_budget + cola_rate, matching CompensationSettings.
    assert (
        _config_assumptions(
            {
                "compensation": {
                    "raise_budget": 0.04,
                    "merit_budget": 0.035,
                    "cola_rate": 0.02,
                }
            }
        )[1]
        == 4.0
    )
    assert (
        _config_assumptions(
            {"compensation": {"merit_budget_percent": 3.0, "cola_rate_percent": 1.5}}
        )[1]
        == 4.5
    )
    assert _cohort_sql("baseline", 2026) == "employee_hire_date < DATE '2026-01-01'"
    assert _cohort_sql("new_hires", 2026) == "employee_hire_date >= DATE '2026-01-01'"

    # Missing year yields None totals (never partial-horizon sums).
    partial = ReportScenario(
        scenario_id="s1",
        name="Alt",
        years=[
            ReportYear(year=2025, employer_cost=1000.0),
            ReportYear(year=2026, employer_cost=None),
        ],
    )
    _store_scenario_forfeitures(
        partial,
        {
            2025: ForfeitureYearOffset(
                year=2025, forfeiture_offset=None, net_employer_cost=1000.0
            ),
            2026: ForfeitureYearOffset(
                year=2026, forfeiture_offset=100.0, net_employer_cost=None
            ),
        },
    )
    assert partial.total_net_employer_cost is None
    assert partial.total_forfeiture_offset is None


@pytest.mark.parametrize(
    ("params", "expected_fragment"),
    [
        (
            {
                "format": "pptx",
                "grandfather_existing": "true",
                "cohort": "new_hires",
            },
            "Grandfathering cannot be combined with a cohort filter",
        ),
        (
            {
                "format": "pptx",
                "grandfather_cutoff_year": 2026,
            },
            "grandfather_cutoff_year requires grandfather_existing=true",
        ),
        (
            {
                "format": "pptx",
                "cost_view": "gross",
                "vesting_schedule": "cliff_3_year",
            },
            "vesting_schedule and forfeiture_policy require cost_view=net",
        ),
        (
            {
                "format": "pptx",
                "cost_view": "gross",
                "forfeiture_policy": "offset_employer_contributions",
            },
            "vesting_schedule and forfeiture_policy require cost_view=net",
        ),
        (
            {
                "format": "pdf",
                "cost_view": "net",
            },
            "Net-of-forfeiture reporting is only supported for PowerPoint",
        ),
        (
            {
                "format": "html",
                "cost_view": "net",
            },
            "Net-of-forfeiture reporting is only supported for PowerPoint",
        ),
    ],
)
def test_report_endpoint_rejects_misleading_option_combinations(
    env: Env, params: dict[str, object], expected_fragment: str
) -> None:
    from fastapi.testclient import TestClient

    from planalign_api.main import create_app

    client = TestClient(create_app())
    response = client.get(
        ENDPOINT.format(ws=env.workspace_id, sid=env.baseline.id),
        params={"compare": env.richer.id, **params},
    )
    assert response.status_code == 400
    assert expected_fragment in response.json()["detail"]


# --------------------------------------------------------------------------
# The report's label always matches its figures (#1462)
# --------------------------------------------------------------------------
def _get_report(env: Env, compare: list[str] | None = None, **params: object):
    from fastapi.testclient import TestClient

    from planalign_api.main import create_app

    selected = [env.richer.id] if compare is None else compare
    return TestClient(create_app()).get(
        ENDPOINT.format(ws=env.workspace_id, sid=env.baseline.id),
        params={"format": "html", "compare": ",".join(selected), **params},
    )


def _build_with(env: Env, compare: list[str] | None = None, **options):
    from planalign_api.services.report_service import ReportOptions

    return build_scenario_report(
        env.storage,
        env.workspace_id,
        env.baseline.id,
        [env.richer.id] if compare is None else compare,
        options=ReportOptions(**options),
    )


def _db_path(env: Env, scenario: Scenario) -> Path:
    return env.storage._scenario_path(env.workspace_id, scenario.id) / (
        "simulation.duckdb"
    )


def _costs(section) -> list[float | None]:
    return [y.employer_cost for y in section.years]


def _stub_grandfathered(
    monkeypatch, scenario_offsets: dict[str, dict[int, str]]
) -> None:
    """Grandfathered cost of 1,000 a year, with the given forfeiture offsets."""
    from decimal import Decimal

    from planalign_api.models.analytics import (
        GrandfatheredCostComparisonResponse,
        GrandfatheredCostSeries,
        GrandfatheredCostYear,
    )
    from planalign_api.models.employer_cost import (
        EmployerCostOffsetRow,
        ForfeiturePolicy,
    )

    def calculate(self, **kwargs) -> GrandfatheredCostComparisonResponse:
        return GrandfatheredCostComparisonResponse(
            baseline_scenario_id=kwargs["baseline_scenario_id"],
            cutoff_year=kwargs["cutoff_year"],
            forfeiture_policy=ForfeiturePolicy.OFFSET_EMPLOYER_CONTRIBUTIONS,
            scenarios=[
                GrandfatheredCostSeries(
                    scenario_id=scenario_id,
                    scenario_name=scenario_id,
                    years=[
                        GrandfatheredCostYear(
                            year=year, total_employer_cost=1000.0, available=True
                        )
                        for year in (2025, 2026)
                    ],
                    employer_cost_offsets=[
                        EmployerCostOffsetRow(
                            simulation_year=year,
                            offset_amount=Decimal(amount),
                            basis_available=True,
                        )
                        for year, amount in offsets.items()
                    ],
                )
                for scenario_id, offsets in scenario_offsets.items()
            ],
        )

    monkeypatch.setattr(
        AnalyticsService, "get_grandfathered_cost_comparison", calculate
    )


def test_grandfathered_report_shows_grandfathered_costs(env):
    """Everyone was hired before 2025, so every design costs what the anchor does."""
    plain = _build_with(env)
    report = _build_with(env, grandfather_existing=True)

    assert report.view_basis.grandfather_existing
    assert report.view_basis.grandfather_cutoff_year == 2025
    assert _costs(plain.scenarios[1]) != _costs(plain.anchor)
    assert _costs(report.anchor) == _costs(plain.anchor)
    assert _costs(report.scenarios[1]) == _costs(plain.anchor)


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("/srv/secret/simulation.duckdb"),
        duckdb.IOException("IO Error: /srv/secret/simulation.duckdb"),
        ValueError("bad /srv/secret/simulation.duckdb"),
    ],
)
def test_failed_grandfathering_fails_the_report_without_leaking_paths(
    env, monkeypatch, caplog, error
):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(AnalyticsService, "get_grandfathered_cost_comparison", fail)
    response = _get_report(env, grandfather_existing="true")

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "Grandfathered costs could not be calculated" in detail
    assert "turn off grandfathering" in detail
    assert "secret" not in detail
    assert "/srv/secret" in caplog.text


def test_net_grandfathered_report_fails_when_forfeitures_cannot_be_read(env):
    """The fixture has no vesting columns, so the real calculation fails."""
    response = _get_report(
        env, format="pptx", grandfather_existing="true", cost_view="net"
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "Net of forfeitures also needs every scenario to cover the same" in detail
    assert "Binder" not in detail and "SELECT" not in detail


def test_unusable_contribution_history_is_named_in_the_error(env, monkeypatch):
    from planalign_api.services.vesting_evidence import VestingEvidenceError

    def fail(*args, **kwargs):
        raise VestingEvidenceError("Vesting basis unavailable: missing tenure")

    monkeypatch.setattr(AnalyticsService, "get_grandfathered_cost_comparison", fail)
    with pytest.raises(ReportRequestError, match="basis unavailable: missing tenure"):
        _build_with(env, grandfather_existing=True, cost_view="net")


def test_scenario_missing_from_grandfathered_result_fails_the_report(env, monkeypatch):
    _stub_grandfathered(monkeypatch, {env.baseline.id: {}})
    with pytest.raises(ReportRequestError, match="calculated for Richer Match"):
        _build_with(env, grandfather_existing=True)


def test_grandfathering_needs_the_anchors_result(env):
    response = _get_report(env, anchor=env.unrun.id, compare=[env.unrun.id])
    assert response.status_code == 200

    response = _get_report(
        env, anchor=env.unrun.id, compare=[env.unrun.id], grandfather_existing="true"
    )
    assert response.status_code == 400
    assert "the anchor, Re-enroll All. Not run yet." in response.json()["detail"]


def test_missing_offsets_leave_grandfathered_net_blank(env, monkeypatch):
    _stub_grandfathered(
        monkeypatch, {env.baseline.id: {2025: "0", 2026: "100"}, env.richer.id: {}}
    )
    report = _build_with(env, grandfather_existing=True, cost_view="net")
    anchor, richer = report.scenarios

    assert [y.net_employer_cost for y in anchor.years] == [1000.0, 900.0]
    assert anchor.total_net_employer_cost == 1900.0
    assert _costs(richer) == [1000.0, 1000.0]
    assert [y.net_employer_cost for y in richer.years] == [None, None]
    assert richer.total_net_employer_cost is None
    assert richer.total_net_difference_from_anchor is None


def test_single_scenario_is_not_labelled_grandfathered(env):
    plain = _build_with(env, compare=[])
    report = _build_with(
        env, compare=[], grandfather_existing=True, grandfather_cutoff_year=2026
    )

    assert _costs(report.anchor) == _costs(plain.anchor)
    assert not report.view_basis.grandfather_existing
    assert report.view_basis.grandfather_cutoff_year is None
    assert "anchor design" not in render_html(report)


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("year", [2027, 2099])
def test_effective_year_after_the_last_simulated_year_is_rejected(env, year, single):
    response = _get_report(env, compare=[] if single else None, effective_year=year)

    assert response.status_code == 400
    assert response.json()["detail"] == (
        f"Effective year {year} is after the last simulated year (2026)"
    )


@pytest.mark.parametrize("year", [2020, 2025])
def test_effective_year_by_the_first_simulated_year_changes_nothing(env, year):
    plain = _build_with(env)
    report = _build_with(env, effective_year=year)

    assert [_costs(s) for s in report.scenarios] == [_costs(s) for s in plain.scenarios]
    assert report.view_basis.effective_year is None
    assert "take effect" not in render_html(report)


def test_single_scenario_does_not_claim_an_effective_year(env):
    report = _build_with(env, compare=[], effective_year=2026)

    assert _costs(report.anchor) == _costs(_build_with(env, compare=[]).anchor)
    assert report.view_basis.effective_year is None
    assert "take effect" not in render_html(report)


@pytest.mark.parametrize("short", ["baseline", "richer"])
def test_last_simulated_year_is_the_latest_of_any_scenario(env, short):
    database = _db_path(env, getattr(env, short))
    database.unlink()
    _build_db(database, 1.0, "run-short", years=(2025,))

    assert _build_with(env, effective_year=2026).view_basis.effective_year == 2026
    with pytest.raises(ReportRequestError, match=r"last simulated year \(2026\)"):
        _build_with(env, effective_year=2027)


def test_effective_year_limits_ignore_the_cohort_filter(env):
    """New hires first appear in 2026, but 2025 is still the first simulated year."""
    for scenario in (env.baseline, env.richer):
        with duckdb.connect(str(_db_path(env, scenario))) as conn:
            conn.execute(
                "UPDATE fct_workforce_snapshot SET employee_hire_date = "
                "DATE '2026-02-01' WHERE employee_id = 'e2' AND simulation_year = 2026"
            )
    report = _build_with(env, cohort="new_hires", effective_year=2026)

    assert [y.year for y in report.anchor.years] == [2026]
    assert report.view_basis.effective_year == 2026


def test_effective_year_needs_the_anchors_result(env):
    response = _get_report(
        env, anchor=env.unrun.id, compare=[env.unrun.id], effective_year=2026
    )
    assert response.status_code == 400
    assert "the anchor, Re-enroll All. Not run yet." in response.json()["detail"]


def test_effective_year_works_when_the_anchor_has_nobody_in_the_cohort(env):
    """The anchor ran; it just hired no one, which Cost Comparison accepts."""
    with duckdb.connect(str(_db_path(env, env.richer))) as conn:
        conn.execute(
            "UPDATE fct_workforce_snapshot SET employee_hire_date = "
            "DATE '2026-02-01' WHERE employee_id = 'e2' AND simulation_year = 2026"
        )
    report = _build_with(env, cohort="new_hires", effective_year=2026)

    assert not report.anchor.available
    assert report.view_basis.effective_year == 2026
    assert [y.year for y in report.scenarios[1].years] == [2026]


def _change_richer_population(env, years: str) -> None:
    with duckdb.connect(str(_db_path(env, env.richer))) as conn:
        conn.execute(
            "DELETE FROM fct_workforce_snapshot WHERE employee_id = 'e2' "
            f"AND simulation_year IN ({years})"
        )


def test_blank_grandfathered_years_are_explained(env):
    _change_richer_population(env, "2026")
    report = _build_with(env, grandfather_existing=True)

    assert [y.employer_cost is None for y in report.scenarios[1].years] == [False, True]
    (warning,) = [
        w for w in report.warnings if w.code == "grandfather_years_unavailable"
    ]
    assert "no grandfathered cost for 2026" in warning.message
    assert "population differs" in warning.message


def test_no_usable_grandfathered_year_fails_the_report(env):
    _change_richer_population(env, "2025, 2026")
    response = _get_report(env, grandfather_existing="true")

    assert response.status_code == 400
    assert "has no grandfathered costs" in response.json()["detail"]
    assert "population differs" in response.json()["detail"]


def test_unusable_contribution_history_leaves_net_blank_with_a_warning(
    env, monkeypatch
):
    def fail(*args, **kwargs):
        raise VestingEvidenceError("Contribution history is incomplete.")

    monkeypatch.setattr(report_service, "read_forfeiture_offsets", fail)
    report = _build_with(env, cost_view="net")

    assert all(s.total_net_employer_cost is None for s in report.scenarios)
    assert [w.code for w in report.warnings].count("forfeitures_unavailable") == 2


def _hire_in_first_year(env, scenario, years: str) -> None:
    """Make e1 a new hire, with rows in ``years`` only."""
    with duckdb.connect(str(_db_path(env, scenario))) as conn:
        conn.execute(
            "UPDATE fct_workforce_snapshot SET employee_hire_date = "
            "DATE '2025-02-01' WHERE employee_id = 'e1'"
        )
        conn.execute(
            "DELETE FROM fct_workforce_snapshot WHERE employee_id = 'e1' "
            f"AND simulation_year NOT IN ({years})"
        )


def test_an_empty_anchor_year_does_not_blank_the_total(env):
    _hire_in_first_year(env, env.richer, "2025, 2026")
    scenario = _build_with(env, cohort="new_hires", effective_year=2026).scenarios[1]

    assert [y.year for y in scenario.years] == [2026]
    assert scenario.total_employer_cost == scenario.years[0].employer_cost


def test_anchor_years_the_scenario_has_no_row_for_are_included(env):
    _hire_in_first_year(env, env.baseline, "2025, 2026")
    _hire_in_first_year(env, env.richer, "2026")
    report = _build_with(env, cohort="new_hires", effective_year=2026)

    scenario = report.scenarios[1]
    assert [y.year for y in scenario.years] == [2025, 2026]
    assert scenario.years[0].employer_cost == report.anchor.years[0].employer_cost


def test_empty_anchor_cohort_is_not_called_unreadable(env):
    _hire_in_first_year(env, env.richer, "2025, 2026")
    report = _build_with(env, cohort="new_hires")

    assert report.anchor.missing_reason == "It has no employees in this group."
    assert "no employees in this group" in " ".join(w.message for w in report.warnings)


def test_effective_year_report_carries_the_page_history_warning(env):
    def codes(**options):
        return [w.code for w in _build_with(env, **options).warnings]

    assert "effective_year_history" in codes(effective_year=2026)
    assert "effective_year_history" not in codes(effective_year=2025)


def test_unreadable_forfeitures_are_reported(env, monkeypatch):
    monkeypatch.setattr(report_service, "read_forfeiture_offsets", lambda *a, **k: {})
    report = _build_with(env, cost_view="net")

    assert [w.code for w in report.warnings].count("forfeitures_unavailable") == 2


def test_scenario_with_an_empty_cohort_shows_the_anchors_early_years(env):
    _hire_in_first_year(env, env.baseline, "2025, 2026")
    anchor_only = _build_with(env, cohort="new_hires")
    assert not anchor_only.scenarios[1].available

    report = _build_with(env, cohort="new_hires", effective_year=2026)
    scenario = report.scenarios[1]
    assert scenario.available
    assert [y.year for y in scenario.years] == [2025]
    assert scenario.total_employer_cost == report.anchor.years[0].employer_cost
    assert scenario.scenario_id in {p.scenario_id for p in report.provenance}


# --------------------------------------------------------------------------
# Net of forfeitures when a cohort or a run has no year to match (#1462)
# --------------------------------------------------------------------------
def _add_vesting_columns(env: Env) -> None:
    """The columns the forfeiture projection reads, absent from the shared fixture."""
    for scenario in (env.baseline, env.richer):
        with duckdb.connect(str(_db_path(env, scenario))) as conn:
            for column in (
                "current_tenure DOUBLE DEFAULT 5",
                "tenure_band VARCHAR DEFAULT '5-9'",
                "annual_hours_worked DOUBLE DEFAULT 2080",
                "total_employer_contributions DECIMAL(12, 2) DEFAULT 1000",
            ):
                conn.execute(f"ALTER TABLE fct_workforce_snapshot ADD COLUMN {column}")


def _add_2027(conn: duckdb.DuckDBPyConnection, employee_id: str) -> None:
    conn.execute(
        "INSERT INTO fct_workforce_snapshot SELECT * REPLACE "
        "(2027 AS simulation_year) FROM fct_workforce_snapshot "
        "WHERE employee_id = ? AND simulation_year = 2026",
        [employee_id],
    )


def _empty_new_hire_cohort_in_2027(env: Env) -> None:
    """One new hire leaves in 2026; only the anchor's leaver forfeits anything."""
    _add_vesting_columns(env)
    for scenario, tenure in ((env.baseline, 1), (env.richer, 30)):
        _hire_in_first_year(env, scenario, "2025, 2026")
        with duckdb.connect(str(_db_path(env, scenario))) as conn:
            conn.execute(
                "UPDATE fct_workforce_snapshot SET current_tenure = ? "
                "WHERE employee_id = 'e1'",
                [tenure],
            )
            conn.execute(
                "UPDATE fct_workforce_snapshot SET employment_status = 'terminated' "
                "WHERE employee_id = 'e1' AND simulation_year = 2026"
            )
            _add_2027(conn, "e2")


def test_net_cohort_keeps_the_offset_of_a_year_with_no_one_left(env):
    """2026's leavers offset 2027, as on Cost Comparison, though no one remains."""
    _empty_new_hire_cohort_in_2027(env)
    report = _build_with(env, cost_view="net", cohort="new_hires")
    anchor, richer = report.scenarios

    last = anchor.years[-1]
    assert (last.year, last.employer_cost) == (2027, 0.0)
    assert last.forfeiture_offset and last.forfeiture_offset > 0
    assert last.net_employer_cost == -last.forfeiture_offset
    assert anchor.total_net_employer_cost == pytest.approx(
        anchor.total_employer_cost - anchor.total_forfeiture_offset
    )

    # The other run forfeits nothing, but still covers the same years.
    assert richer.years[-1].forfeiture_offset == 0
    assert richer.total_net_difference_from_anchor is not None
    assert "year_mismatch" not in {w.code for w in report.warnings}

    summary = next(t for t in report_tables(report) if t.key == "summary")
    assert "Participation (2026)" in summary.header


def test_summary_names_the_rate_year_when_one_cohort_empties_first(env):
    _empty_new_hire_cohort_in_2027(env)
    with duckdb.connect(str(_db_path(env, env.baseline))) as conn:
        conn.execute("INSERT INTO config_irs_limits VALUES (2027, 370000)")
        _add_2027(conn, "e1")
    report = _build_with(env, cost_view="net", cohort="new_hires")

    summary = next(t for t in report_tables(report) if t.key == "summary")
    assert "Participation (final year)" in summary.header
    assert [row[0] for row in summary.rows] == [
        "Baseline (anchor) (rates for 2027)",
        "Richer Match (rates for 2026)",
    ]


def test_a_year_with_an_unknown_cost_is_not_shown_as_free(env):
    """2027 has new hires but no IRS limit, so its cost is missing, not $0."""
    _empty_new_hire_cohort_in_2027(env)
    with duckdb.connect(str(_db_path(env, env.baseline))) as conn:
        _add_2027(conn, "e1")
    anchor = _build_with(env, cost_view="net", cohort="new_hires").anchor

    assert [y.year for y in anchor.years] == [2025, 2026]


def test_grandfathered_net_needs_matching_years(env):
    """Equally long runs over different years must not be added up by position."""
    for scenario, year in ((env.baseline, 2025), (env.richer, 2026)):
        path = _db_path(env, scenario)
        path.unlink()
        _build_db(path, 1.0, f"run-{scenario.name}", years=(year,))
    _add_vesting_columns(env)

    with pytest.raises(ReportRequestError, match="Richer Match.*cover the same years"):
        _build_with(env, grandfather_existing=True, cost_view="net")
