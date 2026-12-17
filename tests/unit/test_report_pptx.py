"""Native PowerPoint report: real tables and charts whose figures equal the PDF's."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

import pytest

from planalign_api.models.report import (
    ReportBaselineBehavior,
    ReportDeferralBucket,
    ReportDefinition,
    ReportModelingInputs,
    ReportPlanDesign,
    ReportPlanDesignSummary,
    ReportProvenance,
    ReportScenario,
    ReportViewBasis,
    ReportYear,
    ScenarioReport,
)
from planalign_api.services.report_pptx import (
    CHART_NAME,
    FOOTER_TOP,
    GREEN,
    table_shape_name,
)
from planalign_api.services.report_pptx_slides import (
    ANCHOR_COLOR,
    COMP_CHART_NAME,
    DEFERRAL_CHART_NAME,
    HEADCOUNT_CHART_NAME,
    SAVINGS_DONUT_NAME,
)
from planalign_api.services.report_render import (
    ReportTable,
    cost_series,
    provenance_table,
    render_html,
    render_report,
    report_tables,
)

pptx = pytest.importorskip("pptx")
from pptx.enum.text import PP_ALIGN  # noqa: E402

pytestmark = [pytest.mark.fast]

LONG = (
    "100% of the first 3%, then 50% of the next 2% deferred (up to 4% of pay). "
    "Requires 1,000 hours in the year and employment on the last day of the year."
)


def _scenario(index: int, years: list[int], gap: int | None) -> ReportScenario:
    cost = 31_400_000 * (1 + 0.21 * index)
    rows = [
        ReportYear(
            year=year,
            employer_cost=None if year == gap else cost * 1.042**k,
            cost_pct_of_capped_pay=4.1 + 0.6 * index,
            participation_rate=71.2 + k,
            average_deferral_rate=None if year == gap else 5.4,
            difference_from_anchor=None if index == 0 else cost * 0.2,
        )
        for k, year in enumerate(years)
    ]
    return ReportScenario(
        scenario_id=f"s{index}",
        name=f"Design {index}",
        is_anchor=index == 0,
        design=ReportPlanDesign(
            eligibility="Eligible to defer after 3 months of service.",
            auto_enrollment="New hires are auto-enrolled at 3% of pay and may opt out.",
            escalation="Deferrals rise 1% a year, up to 10% of pay.",
            match=LONG,
            core="2% of pay, whether or not the employee defers.",
        ),
        years=rows,
        total_employer_cost=sum(r.employer_cost or 0 for r in rows),
        total_cost_pct_of_capped_pay=4.2,
        total_difference_from_anchor=None if index == 0 else -1_234_567.0,
        total_difference_pct_of_anchor=None if index == 0 else -3.45,
    )


def _report(count: int, years: int, missing: bool = False) -> ScenarioReport:
    span = list(range(2026, 2026 + years))
    scenarios = [_scenario(i, span, gap=2028 if i == 1 else None) for i in range(count)]
    if missing:
        scenarios.append(
            ReportScenario(
                scenario_id="gone",
                name="Not run",
                missing_reason="Not run yet.",
                design=scenarios[0].design,
            )
        )
    return ScenarioReport(
        title="Plan design comparison",
        generated_at=datetime(2026, 11, 14, tzinfo=timezone.utc),
        anchor_scenario_id="s0",
        scenarios=scenarios,
        definitions=[
            ReportDefinition(term="design", text="Designs note."),
            ReportDefinition(term="employer_cost", text="Cost note."),
        ],
        provenance=[
            ReportProvenance(
                workspace_id="ws",
                scenario_id=s.scenario_id,
                scenario_name=s.name,
                run_id=f"run-{s.scenario_id}",
                config_fingerprint="f" * 12,
            )
            for s in scenarios
            if s.available
        ],
    )


def _deck(report: ScenarioReport, tmp_path: Path) -> Any:
    return pptx.Presentation(str(render_report(report, tmp_path / "r.pptx", "pptx")))


def _tables(deck: Any, table: ReportTable) -> list[Any]:
    name = table_shape_name(table)
    return [s.table for slide in deck.slides for s in slide.shapes if s.name == name]


def _cells(grid: Any) -> list[list[str]]:
    return [[cell.text for cell in row.cells] for row in grid.rows]


def _slide_titles(deck: Any) -> list[str]:
    return [
        next(s.text_frame.text for s in slide.shapes if s.name == "title")
        for slide in deck.slides
    ]


@pytest.mark.parametrize(
    "report",
    [_report(3, 5, missing=True), _report(6, 10), _report(6, 25), _report(1, 5)],
    ids=["3x5-missing", "6x10", "6x25-paginated", "single"],
)
def test_every_table_cell_equals_the_pdf_table(report, tmp_path):
    deck = _deck(report, tmp_path)
    html = render_html(report)
    for table in [*report_tables(report), provenance_table(report)]:
        pages = _tables(deck, table)
        assert pages, table.key
        rows: list[list[str]] = []
        for grid in pages:
            header, *body = _cells(grid)
            assert header == table.header
            rows += body
        assert rows == table.rows
        for row in table.rows:  # the HTML/PDF renders the same strings
            assert "".join(f"<td>{escape(c)}</td>" for c in row) in html


def test_cells_are_formatted_aligned_and_styled_like_the_pdf(tmp_path):
    report = _report(3, 5, missing=True)
    deck = _deck(report, tmp_path)
    by_key = {t.key: _tables(deck, t)[0] for t in report_tables(report)}
    summary, design = by_key["summary"], by_key["design"]
    total, difference, share = _cells(summary)[2][1:4]
    assert total.startswith("$") and "," in total
    assert (difference, share) == ("−$1,234,567", "−3.5%")
    years = _tables(deck, report_tables(report)[2])[0]
    assert "—" in [row[2] for row in _cells(years)]  # unavailable year is a dash
    for row_index, row in enumerate(summary.rows):
        for col, cell in enumerate(row.cells):
            paragraph = cell.text_frame.paragraphs[0]
            expected = PP_ALIGN.LEFT if col == 0 else PP_ALIGN.RIGHT
            assert paragraph.alignment == expected
            assert paragraph.runs[0].font.size.pt >= 10
            if row_index == 0:
                assert cell.fill.fore_color.rgb == pptx.dml.color.RGBColor.from_string(
                    GREEN
                )
                assert paragraph.runs[0].font.bold
    for row in design.rows:
        for cell in row.cells:
            assert cell.text_frame.paragraphs[0].alignment == PP_ALIGN.LEFT


def test_chart_is_native_with_the_models_series(tmp_path):
    report = _report(3, 5, missing=True)
    deck = _deck(report, tmp_path)
    frames = [s for slide in deck.slides for s in slide.shapes if s.name == CHART_NAME]
    assert len(frames) == 1 and frames[0].has_chart
    chart = frames[0].chart
    assert chart.part.chart_workbook.xlsx_part is not None  # editable data
    plot = chart.plots[0]
    assert list(plot.categories) == [str(y) for y in report.years]
    expected = cost_series(report)
    assert [s.name for s in plot.series] == [s.name for s in expected]
    for series, line in zip(plot.series, expected):
        assert list(series.values) == pytest.approx(line.values)
    assert None in list(plot.series[1].values)  # a gap, not a zero
    assert chart.has_legend
    axis = chart.value_axis.tick_labels
    assert axis.number_format == '$#,##0.0,,"M"' and not axis.number_format_is_linked
    assert chart.chart_type == pptx.enum.chart.XL_CHART_TYPE.COLUMN_CLUSTERED
    anchor_rgb = plot.series[0].format.fill.fore_color.rgb
    alt_rgb = plot.series[1].format.fill.fore_color.rgb
    assert anchor_rgb == pptx.dml.color.RGBColor.from_string(ANCHOR_COLOR)
    assert anchor_rgb != alt_rgb
    assert plot.has_data_labels


def test_six_scenarios_by_ten_years_fit_every_slide(tmp_path):
    deck = _deck(_report(6, 10), tmp_path)
    width, footer = deck.slide_width, pptx.util.Inches(FOOTER_TOP)
    for slide in deck.slides:
        for shape in slide.shapes:
            assert shape.left >= 0 and shape.left + shape.width <= width, shape.name
            if shape.has_table or shape.has_chart:
                assert shape.top + shape.height <= footer, shape.name
    assert not any("(continued)" in t for t in _slide_titles(deck))


def test_long_tables_continue_on_another_slide(tmp_path):
    deck = _deck(_report(6, 25), tmp_path)
    titles = _slide_titles(deck)
    assert "Employer cost by year (continued)" in titles
    footer = pptx.util.Inches(FOOTER_TOP)
    tables = [s for slide in deck.slides for s in slide.shapes if s.has_table]
    assert all(s.top + s.height <= footer for s in tables)


def test_single_scenario_and_missing_result_decks_render(tmp_path):
    single = _deck(_report(1, 5), tmp_path)
    assert not any(t.startswith("Difference") for t in _slide_titles(single))
    lead = " ".join(
        s.text_frame.text for s in single.slides[0].shapes if s.has_text_frame
    )
    assert "Design 0: $" in lead
    missing = _deck(_report(2, 3, missing=True), tmp_path)
    text = " ".join(
        s.text_frame.text for s in missing.slides[0].shapes if s.has_text_frame
    )
    assert "Not run: Not run yet." in text
    design = _tables(missing, report_tables(_report(2, 3, missing=True))[0])[0]
    assert _cells(design)[0][-1] == "Not run (no result)"


def _executive_report(
    scenario_count: int = 2,
    *,
    cost_view: str = "gross",
    subtitle: str | None = None,
    include_appendix: bool = True,
) -> ScenarioReport:
    report = _report(scenario_count, 5)
    for idx, scenario in enumerate(report.scenarios):
        scenario.design_summary = ReportPlanDesignSummary(
            ae_type="New Hires",
            ae_default_rate="3%",
            aip_cap_rate="Not Enabled" if idx == 0 else "10% (+1%/yr)",
            match_short="50% up to 6%",
            core_short=(
                "1% NEC"
                if idx == 0
                else "Age + Years of Service:\n<30 points: 1%\n30-49 points: 2%\n50+ points: 3%"
            ),
            participation_eligibility="Immediate",
            match_eligibility="Immediate",
            core_eligibility="1 year & 1,000 hours",
            match_threshold_pct=6.0,
        )
        for yr in scenario.years:
            yr.active_headcount = 1000 + 25 * (yr.year - 2026)
            yr.terminated_headcount = 120 + 5 * (yr.year - 2026)
            yr.total_compensation = 95_000_000.0 + 4_000_000.0 * (yr.year - 2026)
            yr.capped_compensation = 90_000_000.0 + 3_800_000.0 * (yr.year - 2026)
            yr.employer_match = (yr.employer_cost or 0.0) * 0.75
            yr.employer_core = (yr.employer_cost or 0.0) * 0.25
            if cost_view == "net":
                offset = (
                    0.0 if yr.year == 2026 else 750_000.0 + 150_000.0 * (yr.year - 2027)
                )
                yr.forfeiture_offset = offset
                yr.net_employer_cost = max(0.0, (yr.employer_cost or 0.0) - offset)
        if cost_view == "net":
            scenario.total_forfeiture_offset = sum(
                yr.forfeiture_offset or 0.0 for yr in scenario.years
            )
            scenario.total_net_employer_cost = sum(
                yr.net_employer_cost or 0.0 for yr in scenario.years
            )
    if cost_view == "net":
        anchor_net = report.anchor.total_net_employer_cost or 0.0
        for scenario in report.scenarios:
            if not scenario.is_anchor and scenario.total_net_employer_cost is not None:
                scenario.total_net_difference_from_anchor = (
                    scenario.total_net_employer_cost - anchor_net
                )
    report.view_basis = ReportViewBasis(
        cohort="all",
        cost_view=cost_view,  # type: ignore[arg-type]
        vesting_schedule="cliff_3_year" if cost_view == "net" else None,
        vesting_schedule_label="3-Year Cliff" if cost_view == "net" else None,
        forfeiture_policy=(
            "offset_employer_contributions" if cost_view == "net" else None
        ),
        forfeiture_policy_label=(
            "Offset employer contributions" if cost_view == "net" else None
        ),
        subtitle=subtitle,
        include_appendix=include_appendix,
    )
    report.baseline_behavior = ReportBaselineBehavior(
        reference_year=2026,
        average_total_savings_rate_pct=10.5,
        new_hire_rate_pct=12.0,
        termination_rate_pct=10.0,
        total_employer_contribution=31_400_000.0,
        employer_match_contribution=23_550_000.0,
        employer_core_contribution=7_850_000.0,
        pct_receiving_core=68.0,
        pct_receiving_match=82.0,
        pct_at_or_above_match_threshold=54.0,
        match_threshold_pct=6.0,
        deferral_distribution=[
            ReportDeferralBucket(bucket=b, count=100, percentage=9.1)
            for b in (
                "0%",
                "1%",
                "2%",
                "3%",
                "4%",
                "5%",
                "6%",
                "7%",
                "8%",
                "9%",
                "10%+",
            )
        ],
        source_note="Based on 2026 anchor snapshot (active and terminated employees).",
    )
    report.modeling_inputs = ReportModelingInputs(
        reference_year=2026,
        total_headcount=1120,
        active_headcount=1000,
        terminated_headcount=120,
        participating_total=900,
        participating_active=820,
        participating_terminated=80,
        eligible_compensation_total=90_000_000.0,
        eligible_compensation_active=84_000_000.0,
        eligible_compensation_terminated=6_000_000.0,
        irs_limit_year=2026,
        modeling_years_label="2026 to 2030",
        workforce_growth_rate_pct=3.0,
        compensation_growth_rate_pct=2.5,
        termination_rate_pct=10.0,
    )
    return report


def _all_slide_text(deck: Any) -> str:
    chunks: list[str] = []
    for slide in deck.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                chunks.append(shape.text_frame.text)
            if shape.has_table:
                for row in shape.table.rows:
                    chunks.extend(cell.text for cell in row.cells)
    return "\n".join(chunks)


def test_executive_deck_includes_all_visual_slides_and_stays_vendor_neutral(tmp_path):
    report = _executive_report(
        scenario_count=2, cost_view="net", subtitle="Sample Retirement Plan Review"
    )
    deck = _deck(report, tmp_path)
    titles = _slide_titles(deck)

    assert "Current Retirement Plan Benefits" in titles
    assert "2026 Plan Behavior" in titles
    assert "Plan Design Options Considered" in titles
    assert "Modeling Inputs and Assumptions" in titles
    assert "Projection: Workforce Headcount & Eligible Compensation" in titles
    assert "Plan Design Costs" in titles
    assert "Plan Design Costs: Variance vs. Baseline" in titles
    assert "Forfeiture Offsets by Year" in titles
    assert "Net Cost Impact Summary" in titles

    shape_names = {s.name for slide in deck.slides for s in slide.shapes}
    assert {
        CHART_NAME,
        HEADCOUNT_CHART_NAME,
        COMP_CHART_NAME,
        DEFERRAL_CHART_NAME,
        SAVINGS_DONUT_NAME,
        "table:options-considered",
        "table:modeling-inputs",
        "table:cost-overview-summary",
        "table:cost-variance-summary",
        "table:forfeiture-offsets",
        "table:net-cost-impact",
    } <= shape_names

    # Variance slide carries a Total row at the bottom.
    variance_grid = next(
        s.table
        for slide in deck.slides
        for s in slide.shapes
        if s.name == "table:cost-variance-summary"
    )
    assert _cells(variance_grid)[-1][0] == "Total"

    # Net Cost Impact compares net vs. net: baseline row shows "—" against itself.
    net_grid = next(
        s.table
        for slide in deck.slides
        for s in slide.shapes
        if s.name == "table:net-cost-impact"
    )
    net_rows = _cells(net_grid)
    assert net_rows[1][1] == "—"
    assert net_rows[1][3] == "—"
    assert net_rows[2][3] != "—"

    # Every shape stays inside slide bounds and above the footer.
    width, footer = deck.slide_width, pptx.util.Inches(FOOTER_TOP)
    for slide in deck.slides:
        for shape in slide.shapes:
            assert shape.left >= 0 and shape.left + shape.width <= width, shape.name
            if shape.has_table or shape.has_chart:
                assert shape.top + shape.height <= footer, shape.name

    # Neutrality check: custom subtitle appears, zero firm branding or compliance footnotes.
    all_text = _all_slide_text(deck)
    assert "Sample Retirement Plan Review" in all_text
    assert "Confidential Information for Institutional" not in all_text


def test_multi_option_and_executive_only_deck_options(tmp_path):
    report = _executive_report(scenario_count=4, include_appendix=False)
    deck = _deck(report, tmp_path)
    titles = _slide_titles(deck)
    assert "Plan Design Costs" in titles
    assert "Appendix: provenance" not in titles
    assert "Notes" not in titles

    # Multi-option cost overview uses the 2-column left summary table + right chart.
    cost_slide = next(
        slide
        for slide in deck.slides
        if any(s.name == CHART_NAME for s in slide.shapes)
    )
    summary_shape = next(
        s for s in cost_slide.shapes if s.name == "table:cost-overview-summary"
    )
    chart_shape = next(s for s in cost_slide.shapes if s.name == CHART_NAME)
    assert summary_shape.left < chart_shape.left
    assert len(summary_shape.table.columns) == 2
