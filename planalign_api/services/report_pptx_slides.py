"""Executive PowerPoint slide builders for PlanAlign comparison reports.

Every slide is vendor-neutral and built exclusively from native PowerPoint
shapes, tables, and embedded-workbook charts so analysts can edit text,
styling, and chart series directly in PowerPoint.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from planalign_api.models.report import (
    ReportBaselineBehavior,
    ReportModelingInputs,
    ReportPlanDesign,
    ReportPlanDesignSummary,
    ReportScenario,
    ScenarioReport,
)
from planalign_api.services.report_render import cost_series, largest_cost
from planalign_core.spreadsheet_safety import neutralize_formula

SLIDE_W, SLIDE_H = 13.333, 7.5
MARGIN = 0.5
CONTENT_W = SLIDE_W - 2 * MARGIN
BODY_TOP = 1.25
FOOTER_TOP = 7.02
BODY_BOTTOM = FOOTER_TOP - 0.12

# Neutral executive palette (anchor = charcoal slate; alternatives = high-contrast accents)
ANCHOR_COLOR = "5C6670"
SCENARIO_COLORS = (
    "1B5E3A",  # deep forest green
    "1565C0",  # cobalt blue
    "2E7D32",  # emerald green
    "0D3B66",  # deep navy
    "6A3D9A",  # plum
    "B45309",  # warm amber
)
NAVY = "102A43"
DARK_HEADER = "2B2D2F"
SLATE = "486581"
GREEN = "2F7D32"
DARK = "1F3B2A"
INK = "273238"
MUTED = "64736D"
AMBER = "D97706"
OLIVE = "6B6E18"
BAND = "F1F6F2"
LIGHT_GRAY = "F3F4F6"
GRID_GRAY = "D6DED9"
AXIS_GRAY = "9AA6A0"
WHITE = "FFFFFF"
FONT = "Arial"

CHART_NAME = "chart:employer-cost"
HEADCOUNT_CHART_NAME = "chart:workforce-headcount"
COMP_CHART_NAME = "chart:eligible-compensation"
DEFERRAL_CHART_NAME = "chart:deferral-distribution"
SAVINGS_DONUT_NAME = "chart:total-savings-rate"

NewSlideFn = Callable[[Any, ScenarioReport, str, str | None], Any]


# --------------------------------------------------------------------------
# Styling & formatting helpers
# --------------------------------------------------------------------------
def rgb(hex_color: str) -> Any:
    from pptx.dml.color import RGBColor

    return RGBColor.from_string(hex_color.lstrip("#"))


def style_font(font: Any, size: float, color: str, bold: bool = False) -> None:
    from pptx.util import Pt

    font.name = FONT
    font.size = Pt(size)
    font.bold = bold
    font.color.rgb = rgb(color)


def scenario_color(scenario: ReportScenario, alt_index: int) -> str:
    if scenario.is_anchor:
        return ANCHOR_COLOR
    return SCENARIO_COLORS[alt_index % len(SCENARIO_COLORS)]


def scenario_color_map(scenarios: list[ReportScenario]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    alt_idx = 0
    for scenario in scenarios:
        mapping[scenario.scenario_id] = scenario_color(scenario, alt_idx)
        if not scenario.is_anchor:
            alt_idx += 1
    return mapping


def axis_number_format(largest: float) -> str:
    """Excel format for currency axes and data labels, scaled to the data."""
    if largest >= 1e6:
        return '$#,##0.0,,"M"'
    if largest >= 1e4:
        return '$#,##0,"K"'
    return "$#,##0"


def money_scale(values: list[float]) -> tuple[float, str, str]:
    largest = max((abs(v) for v in values), default=0.0)
    if largest >= 1e6:
        return 1e6, "M", "in Millions"
    if largest >= 1e4:
        return 1e3, "K", "in Thousands"
    return 1.0, "", "in Dollars"


def format_scaled_money(
    value: float | None,
    scale: float,
    suffix: str,
    decimals: int = 1,
    parens: bool = False,
) -> str:
    if value is None:
        return "—"
    scaled = abs(value) / scale
    formatted = f"${scaled:,.{decimals}f}{suffix}" if scale > 1 else f"${scaled:,.0f}"
    if value < 0:
        return f"({formatted})" if parens else f"−{formatted}"
    return formatted


def format_compact_money(value: float | None, parens: bool = False) -> str:
    if value is None:
        return "—"
    scale, suffix, _ = money_scale([value])
    return format_scaled_money(value, scale, suffix, decimals=1, parens=parens)


def _add_box(
    slide: Any,
    left: float,
    top: float,
    width: float,
    height: float,
    lines: list[tuple[str, float, str, bool]],
    align: Any = None,
    name: str | None = None,
) -> Any:
    from pptx.util import Inches, Pt

    box = slide.shapes.add_textbox(
        Inches(left), Inches(top), Inches(width), Inches(height)
    )
    if name:
        box.name = name
    frame = box.text_frame
    frame.word_wrap = True
    frame.margin_left = frame.margin_right = Inches(0.04)
    frame.margin_top = frame.margin_bottom = Inches(0.02)
    for idx, (text, size, color, bold) in enumerate(lines):
        para = frame.paragraphs[0] if idx == 0 else frame.add_paragraph()
        if align is not None:
            para.alignment = align
        run = para.add_run()
        run.text = text
        style_font(run.font, size, color, bold)
        para.space_after = Pt(2)
    return box


def _style_cell(
    cell: Any,
    text: str,
    size: float,
    color: str,
    fill: str,
    bold: bool = False,
    align: Any = None,
) -> None:
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.util import Inches

    cell.text = text
    cell.vertical_anchor = MSO_ANCHOR.MIDDLE
    cell.fill.solid()
    cell.fill.fore_color.rgb = rgb(fill)
    cell.margin_left = cell.margin_right = Inches(0.08)
    cell.margin_top = cell.margin_bottom = Inches(0.04)
    for para in cell.text_frame.paragraphs:
        para.alignment = align if align is not None else PP_ALIGN.LEFT
        for run in para.runs:
            style_font(run.font, size, color, bold)


def _concise_formula(
    design: ReportPlanDesign | None, summary: ReportPlanDesignSummary | None = None
) -> str:
    if summary is not None:
        parts: list[str] = []
        if summary.match_short and summary.match_short != "None":
            parts.append(f"{summary.match_short.splitlines()[0]} Match")
        if summary.core_short and summary.core_short != "None":
            first = summary.core_short.splitlines()[0]
            parts.append(
                first if "NEC" in first or "Core" in first else f"{first} Core"
            )
        if parts:
            return ", ".join(parts)
        if summary.match_short == "None" and summary.core_short == "None":
            return "No employer match or core"
    if design is None:
        return "Plan design not recorded"
    raw = design.match if design.match else design.core
    return raw[:72] + ("…" if len(raw) > 72 else "")


def _has_executive_design(summary: ReportPlanDesignSummary | None) -> bool:
    if summary is None:
        return False
    return any(
        getattr(summary, field) is not None
        for field in (
            "ae_type",
            "ae_default_rate",
            "match_short",
            "core_short",
            "participation_eligibility",
        )
    )


def _basis_note(report: ScenarioReport) -> str | None:
    basis = report.view_basis
    if basis is None:
        return None
    parts: list[str] = []
    if basis.cohort == "baseline":
        parts.append("existing employees only")
    elif basis.cohort == "new_hires":
        parts.append("new hires only")
    if basis.grandfather_existing:
        cutoff = basis.grandfather_cutoff_year
        parts.append(
            f"existing employees hired before {cutoff} grandfathered on baseline"
            if cutoff
            else "existing employees grandfathered on baseline"
        )
    else:
        parts.append("all employees follow modeled design")
    if basis.effective_year is not None:
        parts.append(f"alternatives effective {basis.effective_year}")
    has_forfeiture_slides = any(
        y.forfeiture_offset is not None
        for s in report.scenarios
        if s.available
        for y in s.years
    )
    if basis.cost_view == "net" and basis.vesting_schedule_label:
        if has_forfeiture_slides:
            parts.append(
                f"gross employer cost shown; see forfeiture & net impact slides for "
                f"{basis.vesting_schedule_label}"
            )
        else:
            parts.append("gross employer cost shown (no measurable forfeiture offsets)")
    return "Note: " + "; ".join(parts) + "."


# --------------------------------------------------------------------------
# Slide 1: Current / Baseline Plan Benefits Overview (3-column layout)
# --------------------------------------------------------------------------
def add_baseline_benefits_slide(
    deck: Any, report: ScenarioReport, new_slide: NewSlideFn
) -> None:
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    design = report.anchor.design
    summary = report.anchor.design_summary
    if not _has_executive_design(summary) or summary is None:
        return
    slide = new_slide(deck, report, "Current Retirement Plan Benefits", None)

    banner = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE,
        Inches(MARGIN),
        Inches(BODY_TOP),
        Inches(CONTENT_W),
        Inches(0.55),
    )
    banner.fill.solid()
    banner.fill.fore_color.rgb = rgb(DARK)
    banner.line.fill.background()
    _add_box(
        slide,
        MARGIN + 0.15,
        BODY_TOP + 0.08,
        CONTENT_W - 0.3,
        0.4,
        [(f"BASELINE PLAN DESIGN — {report.anchor.name.upper()}", 14, WHITE, True)],
        align=PP_ALIGN.CENTER,
    )

    columns = [
        (
            "AUTO-SOLUTIONS",
            GREEN,
            [
                (
                    "Auto-Enrollment (AE)",
                    (
                        f"{summary.ae_type or '—'} @ {summary.ae_default_rate}"
                        if summary.ae_type not in (None, "Not Enabled")
                        and summary.ae_default_rate
                        else (summary.ae_type or "Not recorded")
                    ),
                ),
                ("Auto-Escalation / Cap", summary.aip_cap_rate or "Not recorded"),
            ],
        ),
        (
            "EMPLOYER CONTRIBUTION",
            NAVY,
            [
                (
                    "Employer Match",
                    summary.match_short or (design.match if design else "—"),
                ),
                (
                    "Employer Core / NEC",
                    summary.core_short or (design.core if design else "—"),
                ),
            ],
        ),
        (
            "ELIGIBILITY",
            OLIVE,
            [
                (
                    "Participation Eligibility",
                    summary.participation_eligibility
                    or (design.eligibility if design else "—"),
                ),
                (
                    "Employer Match Eligibility",
                    summary.match_eligibility or "Immediate",
                ),
                ("Employer Core Eligibility", summary.core_eligibility or "Immediate"),
            ],
        ),
    ]
    gap = 0.35
    col_w = (CONTENT_W - 2 * gap) / 3
    top = BODY_TOP + 0.85
    for idx, (heading, pill_color, items) in enumerate(columns):
        left = MARGIN + idx * (col_w + gap)
        pill = slide.shapes.add_shape(
            MSO_SHAPE.ROUNDED_RECTANGLE,
            Inches(left),
            Inches(top),
            Inches(col_w),
            Inches(0.46),
        )
        pill.fill.solid()
        pill.fill.fore_color.rgb = rgb(pill_color)
        pill.line.fill.background()
        _add_box(
            slide,
            left + 0.12,
            top + 0.08,
            col_w - 0.24,
            0.32,
            [(heading, 11, WHITE, True)],
            align=PP_ALIGN.CENTER,
        )
        row_y = top + 0.72
        for label, value in items:
            _add_box(
                slide,
                left,
                row_y,
                col_w * 0.44,
                0.95,
                [(label, 11, pill_color, True)],
            )
            _add_box(
                slide,
                left + col_w * 0.46,
                row_y,
                col_w * 0.54,
                0.95,
                [(value, 11, INK, False)],
            )
            row_y += 1.25


# --------------------------------------------------------------------------
# Slide 2: Baseline Plan Behavior & Diagnostics
# --------------------------------------------------------------------------
def add_baseline_behavior_slide(
    deck: Any, report: ScenarioReport, new_slide: NewSlideFn
) -> None:
    behavior = report.baseline_behavior
    if behavior is None:
        return
    slide = new_slide(deck, report, f"{behavior.reference_year} Plan Behavior", None)
    _add_savings_rate_callout(slide, behavior)
    _add_behavior_metrics_table(slide, behavior)
    _add_deferral_panel(slide, report, behavior)
    if behavior.source_note:
        _add_box(
            slide,
            MARGIN,
            BODY_BOTTOM - 0.35,
            CONTENT_W,
            0.32,
            [(behavior.source_note, 9, MUTED, False)],
        )


def _add_savings_rate_callout(slide: Any, behavior: ReportBaselineBehavior) -> None:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    rate = behavior.average_total_savings_rate_pct
    if rate is not None:
        clamped = max(0.0, min(100.0, rate))
        data = CategoryChartData()
        data.categories = ["Total Savings Rate", "Remaining"]
        data.add_series("Savings", (clamped, max(0.0, 100.0 - clamped)))
        frame = slide.shapes.add_chart(
            XL_CHART_TYPE.DOUGHNUT,
            Inches(MARGIN),
            Inches(BODY_TOP + 0.05),
            Inches(1.65),
            Inches(1.65),
            data,
        )
        frame.name = SAVINGS_DONUT_NAME
        chart = frame.chart
        chart.has_legend = False
        chart.has_title = False
        pts = chart.plots[0].series[0].points
        pts[0].format.fill.solid()
        pts[0].format.fill.fore_color.rgb = rgb(NAVY)
        pts[1].format.fill.solid()
        pts[1].format.fill.fore_color.rgb = rgb(GRID_GRAY)
    rate_text = f"{rate:.1f}%" if rate is not None else "—"
    _add_box(
        slide,
        MARGIN + 1.8,
        BODY_TOP + 0.12,
        2.95,
        1.55,
        [
            (rate_text, 28, NAVY, True),
            (
                "Average Total Savings Rate\n(Employee & Employer)\nfor all eligible employees",
                11,
                INK,
                False,
            ),
        ],
    )


def _add_behavior_metrics_table(slide: Any, behavior: ReportBaselineBehavior) -> None:
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    er_total = format_compact_money(behavior.total_employer_contribution)
    er_match = format_compact_money(behavior.employer_match_contribution)
    er_core = format_compact_money(behavior.employer_core_contribution)
    rows = [
        ("Metric", f"{behavior.reference_year} Year"),
        (
            "New Hire Rate",
            (
                f"{behavior.new_hire_rate_pct:.1f}%"
                if behavior.new_hire_rate_pct is not None
                else "—"
            ),
        ),
        (
            "Termination Rate",
            (
                f"{behavior.termination_rate_pct:.1f}%"
                if behavior.termination_rate_pct is not None
                else "—"
            ),
        ),
        (
            "Total ER Contribution",
            f"{er_total}\n({er_match} Match + {er_core} Core)",
        ),
    ]
    shape = slide.shapes.add_table(
        len(rows), 2, Inches(MARGIN), Inches(3.35), Inches(4.65), Inches(2.55)
    )
    shape.name = "table:baseline-behavior"
    grid = shape.table
    grid.columns[0].width = Inches(2.15)
    grid.columns[1].width = Inches(2.50)
    heights = [0.42, 0.56, 0.56, 0.88]
    for r_idx, (label, val) in enumerate(rows):
        grid.rows[r_idx].height = Inches(heights[r_idx])
        is_hdr = r_idx == 0
        fill = DARK_HEADER if is_hdr else (BAND if r_idx % 2 == 1 else WHITE)
        fg = WHITE if is_hdr else INK
        _style_cell(grid.cell(r_idx, 0), label, 10, fg, fill, bold=True)
        _style_cell(
            grid.cell(r_idx, 1),
            val,
            10,
            fg,
            fill,
            bold=is_hdr or r_idx == 3,
            align=PP_ALIGN.CENTER,
        )


def _add_deferral_panel(
    slide: Any, report: ScenarioReport, behavior: ReportBaselineBehavior
) -> None:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    left = MARGIN + 5.1
    width = CONTENT_W - 5.1
    _add_box(
        slide,
        left,
        BODY_TOP,
        width,
        0.35,
        [
            (
                "Percent of participants by elective employee deferral (active)",
                12,
                INK,
                True,
            )
        ],
    )
    summary = report.anchor.design_summary
    strip_items = [
        ("AE", summary.ae_default_rate if summary and summary.ae_default_rate else "—"),
        (
            "Employer Match",
            (
                summary.match_short.splitlines()[0]
                if summary and summary.match_short
                else "—"
            ),
        ),
        (
            "Employer Core",
            (
                summary.core_short.splitlines()[0]
                if summary and summary.core_short
                else "—"
            ),
        ),
    ]
    strip = slide.shapes.add_table(
        1, 6, Inches(left), Inches(BODY_TOP + 0.36), Inches(width), Inches(0.42)
    )
    strip.name = "table:behavior-design-strip"
    col_ws = [0.55, 0.95, 1.35, 1.85, 1.25, width - 5.95]
    for idx, cw in enumerate(col_ws):
        strip.table.columns[idx].width = Inches(max(0.5, cw))
    for i, (lbl, val) in enumerate(strip_items):
        _style_cell(strip.table.cell(0, 2 * i), lbl, 9, MUTED, LIGHT_GRAY, bold=True)
        _style_cell(
            strip.table.cell(0, 2 * i + 1),
            val,
            9,
            INK,
            WHITE,
            bold=False,
            align=PP_ALIGN.CENTER,
        )

    if behavior.deferral_distribution:
        data = CategoryChartData(number_format='0"%"')
        data.categories = [b.bucket for b in behavior.deferral_distribution]
        data.add_series(
            "Participants", [b.percentage for b in behavior.deferral_distribution]
        )
        frame = slide.shapes.add_chart(
            XL_CHART_TYPE.COLUMN_CLUSTERED,
            Inches(left),
            Inches(BODY_TOP + 0.85),
            Inches(width),
            Inches(2.75),
            data,
        )
        frame.name = DEFERRAL_CHART_NAME
        chart = frame.chart
        chart.has_legend = False
        chart.has_title = False
        style_font(chart.font, 10, INK)
        chart.value_axis.visible = False
        chart.value_axis.has_major_gridlines = False
        chart.category_axis.format.line.color.rgb = rgb(AXIS_GRAY)
        plot = chart.plots[0]
        plot.gap_width = 80
        plot.has_data_labels = True
        labels = plot.data_labels
        labels.position = XL_LABEL_POSITION.OUTSIDE_END
        labels.number_format = '0"%"'
        labels.number_format_is_linked = False
        style_font(labels.font, 9, INK, bold=True)
        threshold = behavior.match_threshold_pct
        series = plot.series[0]
        for idx, bucket in enumerate(behavior.deferral_distribution):
            pt = series.points[idx]
            pt.format.fill.solid()
            pt.format.fill.fore_color.rgb = rgb(_bucket_color(bucket.bucket, threshold))
            pt.format.line.fill.background()

    kpis = [
        (
            (
                f"{behavior.pct_receiving_core:.0f}%"
                if behavior.pct_receiving_core is not None
                else "—"
            ),
            "% of participants\nreceiving employer core",
        ),
        (
            (
                f"{behavior.pct_receiving_match:.0f}%"
                if behavior.pct_receiving_match is not None
                else "—"
            ),
            "% of participants\nreceiving employer match",
        ),
        (
            (
                f"{behavior.pct_at_or_above_match_threshold:.0f}%"
                if behavior.pct_at_or_above_match_threshold is not None
                else "—"
            ),
            (
                f"% contributing\n{behavior.match_threshold_pct:g}% or more"
                if behavior.match_threshold_pct is not None
                else "% at match threshold"
            ),
        ),
    ]
    kpi_w = width / 3
    for idx, (stat, caption) in enumerate(kpis):
        _add_box(
            slide,
            left + idx * kpi_w,
            BODY_TOP + 3.72,
            kpi_w,
            1.3,
            [(stat, 24, NAVY, True), (caption, 10, INK, False)],
            align=PP_ALIGN.CENTER,
        )


def _bucket_color(bucket: str, threshold: float | None) -> str:
    if bucket == "0%":
        return AMBER
    if threshold is None:
        return SLATE
    digits = bucket.rstrip("%+")
    try:
        numeric = float(digits)
    except ValueError:
        return SLATE
    return GREEN if numeric >= threshold else SLATE


# --------------------------------------------------------------------------
# Slide 3: Plan Design Options Considered (Color-Coded Matrix)
# --------------------------------------------------------------------------
def add_options_considered_slide(
    deck: Any, report: ScenarioReport, new_slide: NewSlideFn
) -> None:
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    if not report.is_comparison or not any(
        _has_executive_design(s.design_summary) for s in report.scenarios
    ):
        return
    slide = new_slide(deck, report, "Plan Design Options Considered", None)
    colors = scenario_color_map(report.scenarios)
    rows: list[tuple[str, Callable[[ReportScenario], str]]] = [
        (
            "Auto-Enrollment (AE) Type",
            lambda s: (s.design_summary.ae_type or "—") if s.design_summary else "—",
        ),
        (
            "AE Default Rate",
            lambda s: (
                (s.design_summary.ae_default_rate or "—") if s.design_summary else "—"
            ),
        ),
        (
            "Auto-Escalation / Cap Rate",
            lambda s: (
                (s.design_summary.aip_cap_rate or "—") if s.design_summary else "—"
            ),
        ),
        (
            "Employer DC Match Design",
            lambda s: (
                s.design_summary.match_short
                if s.design_summary and s.design_summary.match_short
                else (s.design.match if s.design else "—")
            ),
        ),
        (
            "Employer DC Core Design",
            lambda s: (
                s.design_summary.core_short
                if s.design_summary and s.design_summary.core_short
                else (s.design.core if s.design else "—")
            ),
        ),
        (
            "Match Eligibility",
            lambda s: (
                (s.design_summary.match_eligibility or "Immediate")
                if s.design_summary
                else "—"
            ),
        ),
        (
            "Core Eligibility",
            lambda s: (
                (s.design_summary.core_eligibility or "Immediate")
                if s.design_summary
                else "—"
            ),
        ),
    ]
    n_cols = 1 + len(report.scenarios)
    n_rows = 1 + len(rows)
    avail_h = BODY_BOTTOM - BODY_TOP - 0.1
    header_h = 0.62
    weights = [1.0, 0.9, 0.9, 1.5, 2.2, 1.0, 1.0]
    unit_h = (avail_h - header_h) / sum(weights)
    row_hs = [header_h] + [w * unit_h for w in weights]
    shape = slide.shapes.add_table(
        n_rows,
        n_cols,
        Inches(MARGIN),
        Inches(BODY_TOP),
        Inches(CONTENT_W),
        Inches(sum(row_hs)),
    )
    shape.name = "table:options-considered"
    grid = shape.table
    first_w = 2.45
    rest_w = (CONTENT_W - first_w) / len(report.scenarios)
    grid.columns[0].width = Inches(first_w)
    for idx in range(len(report.scenarios)):
        grid.columns[idx + 1].width = Inches(rest_w)

    font_pt = 10 if len(report.scenarios) <= 3 else 9
    grid.rows[0].height = Inches(row_hs[0])
    _style_cell(grid.cell(0, 0), "", font_pt, INK, WHITE, bold=True)
    for idx, scenario in enumerate(report.scenarios):
        hdr_fill = DARK_HEADER if scenario.is_anchor else colors[scenario.scenario_id]
        label = (
            f"Current Plan Design\n{scenario.name}"
            if scenario.is_anchor
            else scenario.name
        )
        _style_cell(
            grid.cell(0, idx + 1),
            label,
            font_pt,
            WHITE,
            hdr_fill,
            bold=True,
            align=PP_ALIGN.CENTER,
        )
    for r_idx, (row_label, getter) in enumerate(rows, 1):
        grid.rows[r_idx].height = Inches(row_hs[r_idx])
        fill = BAND if r_idx % 2 == 1 else WHITE
        _style_cell(grid.cell(r_idx, 0), row_label, font_pt, INK, fill, bold=True)
        for c_idx, scenario in enumerate(report.scenarios, 1):
            _style_cell(
                grid.cell(r_idx, c_idx),
                getter(scenario),
                font_pt,
                INK,
                fill,
                align=PP_ALIGN.CENTER,
            )


# --------------------------------------------------------------------------
# Slide 4: Modeling Inputs and Assumptions
# --------------------------------------------------------------------------
def add_modeling_inputs_slide(
    deck: Any, report: ScenarioReport, new_slide: NewSlideFn
) -> None:
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    inputs = report.modeling_inputs
    if inputs is None:
        return
    slide = new_slide(deck, report, "Modeling Inputs and Assumptions", None)
    rows = _modeling_input_rows(inputs)
    avail_h = min(5.3, BODY_BOTTOM - BODY_TOP - 0.1)
    header_h = 0.48
    row_h = (avail_h - header_h) / len(rows)
    shape = slide.shapes.add_table(
        1 + len(rows),
        2,
        Inches(MARGIN),
        Inches(BODY_TOP + 0.1),
        Inches(CONTENT_W),
        Inches(header_h + row_h * len(rows)),
    )
    shape.name = "table:modeling-inputs"
    grid = shape.table
    grid.columns[0].width = Inches(CONTENT_W * 0.48)
    grid.columns[1].width = Inches(CONTENT_W * 0.52)
    grid.rows[0].height = Inches(header_h)
    _style_cell(grid.cell(0, 0), "Element", 11, WHITE, DARK_HEADER, bold=True)
    _style_cell(
        grid.cell(0, 1),
        "Inputs and Assumptions",
        11,
        WHITE,
        DARK_HEADER,
        bold=True,
        align=PP_ALIGN.CENTER,
    )
    for idx, (label, value) in enumerate(rows, 1):
        grid.rows[idx].height = Inches(row_h)
        fill = BAND if idx % 2 == 1 else WHITE
        _style_cell(grid.cell(idx, 0), label, 10, INK, fill, bold=True)
        _style_cell(
            grid.cell(idx, 1), value, 10, INK, fill, bold=False, align=PP_ALIGN.CENTER
        )


def _modeling_input_rows(inputs: ReportModelingInputs) -> list[tuple[str, str]]:
    yr = inputs.reference_year
    yr_tag = f"as of {yr} baseline" if yr else "baseline"
    rows: list[tuple[str, str]] = []
    if inputs.total_headcount is not None:
        detail = (
            f"{inputs.total_headcount:,} "
            f"({inputs.active_headcount or 0:,} active + "
            f"{inputs.terminated_headcount or 0:,} terminated)"
        )
        rows.append((f"Total workforce ({yr_tag})", detail))
    if inputs.participating_total is not None:
        detail = (
            f"{inputs.participating_total:,} "
            f"({inputs.participating_active or 0:,} active + "
            f"{inputs.participating_terminated or 0:,} terminated)"
        )
        rows.append((f"Total participating ({yr_tag})", detail))
    if inputs.eligible_compensation_total is not None:
        tot = format_compact_money(inputs.eligible_compensation_total)
        act = format_compact_money(inputs.eligible_compensation_active)
        trm = format_compact_money(inputs.eligible_compensation_terminated)
        cap_note = (
            f"\n(considers IRS {inputs.irs_limit_year} limits)"
            if inputs.irs_limit_year
            else ""
        )
        rows.append(
            (
                f"Total Eligible Compensation ({yr_tag}){cap_note}",
                f"{tot} ({act} active + {trm} terminated)",
            )
        )
    if inputs.modeling_years_label:
        rows.append(("Modeling Years", inputs.modeling_years_label))
    if inputs.workforce_growth_rate_pct is not None:
        rows.append(
            (
                "Workforce Growth Rate (assumed)",
                f"{inputs.workforce_growth_rate_pct:g}% per year",
            )
        )
    if inputs.compensation_growth_rate_pct is not None:
        rows.append(
            (
                "Target Compensation Growth (assumed)",
                f"{inputs.compensation_growth_rate_pct:g}% per year",
            )
        )
    if inputs.termination_rate_pct is not None:
        rows.append(("Annual Termination Rate", f"{inputs.termination_rate_pct:g}%"))
    return rows


# --------------------------------------------------------------------------
# Slide 5: Workforce Headcount & Eligible Compensation Projections
# --------------------------------------------------------------------------
def add_workforce_projection_slide(
    deck: Any, report: ScenarioReport, new_slide: NewSlideFn
) -> None:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
    from pptx.util import Inches

    anchor = report.anchor
    if not anchor.available:
        return
    rows = [
        y
        for y in anchor.years
        if y.active_headcount is not None
        and y.terminated_headcount is not None
        and y.capped_compensation is not None
    ]
    if not rows:
        return
    slide = new_slide(
        deck,
        report,
        "Projection: Workforce Headcount & Eligible Compensation",
        None,
    )
    categories = [neutralize_formula(str(r.year)) for r in rows]
    half_w = (CONTENT_W - 0.45) / 2
    chart_top = BODY_TOP + 0.55
    chart_h = BODY_BOTTOM - chart_top - 0.15

    # Left chart: Stacked Active + Terminated Headcount
    _add_box(
        slide,
        MARGIN,
        BODY_TOP + 0.05,
        half_w,
        0.45,
        [("Workforce headcount at year-end (Active + Terminated)", 12, INK, True)],
    )
    hc_data = CategoryChartData(number_format="#,##0")
    hc_data.categories = categories
    hc_data.add_series("Active", [r.active_headcount for r in rows])
    hc_data.add_series("Terminated", [r.terminated_headcount for r in rows])
    hc_frame = slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_STACKED,
        Inches(MARGIN),
        Inches(chart_top),
        Inches(half_w),
        Inches(chart_h),
        hc_data,
    )
    hc_frame.name = HEADCOUNT_CHART_NAME
    hc_chart = hc_frame.chart
    hc_chart.has_legend = True
    hc_chart.legend.position = XL_LEGEND_POSITION.TOP
    hc_chart.legend.include_in_layout = False
    style_font(hc_chart.font, 10, INK)
    hc_chart.value_axis.visible = False
    hc_chart.value_axis.has_major_gridlines = False
    hc_chart.category_axis.format.line.color.rgb = rgb(AXIS_GRAY)
    hc_plot = hc_chart.plots[0]
    hc_plot.gap_width = 75
    hc_plot.has_data_labels = True
    hc_plot.data_labels.position = XL_LABEL_POSITION.CENTER
    hc_plot.data_labels.number_format = "#,##0"
    style_font(hc_plot.data_labels.font, 9, WHITE, bold=True)
    for idx, color in enumerate((NAVY, DARK_HEADER)):
        s = hc_plot.series[idx]
        s.format.fill.solid()
        s.format.fill.fore_color.rgb = rgb(color)
        s.format.line.fill.background()

    # Right chart: Eligible (Capped) Compensation
    comp_vals = [float(r.capped_compensation or 0.0) for r in rows]
    _, _, unit_title = money_scale(comp_vals)
    comp_fmt = axis_number_format(max(comp_vals, default=0.0))
    right_x = MARGIN + half_w + 0.45
    _add_box(
        slide,
        right_x,
        BODY_TOP + 0.05,
        half_w,
        0.45,
        [(f"Total Eligible Compensation ({unit_title})", 12, INK, True)],
    )
    comp_data = CategoryChartData(number_format=comp_fmt)
    comp_data.categories = categories
    comp_data.add_series("Eligible Compensation", comp_vals)
    comp_frame = slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED,
        Inches(right_x),
        Inches(chart_top),
        Inches(half_w),
        Inches(chart_h),
        comp_data,
    )
    comp_frame.name = COMP_CHART_NAME
    comp_chart = comp_frame.chart
    comp_chart.has_legend = False
    style_font(comp_chart.font, 10, INK)
    comp_chart.value_axis.visible = False
    comp_chart.value_axis.has_major_gridlines = False
    comp_chart.category_axis.format.line.color.rgb = rgb(AXIS_GRAY)
    comp_plot = comp_chart.plots[0]
    comp_plot.gap_width = 85
    comp_plot.has_data_labels = True
    comp_plot.data_labels.position = XL_LABEL_POSITION.OUTSIDE_END
    comp_plot.data_labels.number_format = comp_fmt
    comp_plot.data_labels.number_format_is_linked = False
    style_font(comp_plot.data_labels.font, 9, INK, bold=True)
    comp_series = comp_plot.series[0]
    comp_series.format.fill.solid()
    comp_series.format.fill.fore_color.rgb = rgb(DARK)
    comp_series.format.line.fill.background()


# --------------------------------------------------------------------------
# Slide 6: Plan Design Costs Overview (Clustered Column + Adaptive Summary)
# --------------------------------------------------------------------------
def add_cost_overview_slide(
    deck: Any, report: ScenarioReport, new_slide: NewSlideFn
) -> None:
    available = [s for s in report.scenarios if s.available]
    if not available:
        return
    slide = new_slide(deck, report, "Plan Design Costs", None)
    colors = scenario_color_map(available)
    if len(available) <= 2:
        _cost_overview_two_scenario(slide, report, available, colors)
    else:
        _cost_overview_multi_option(slide, report, available, colors)


def _add_clustered_cost_chart(
    slide: Any,
    report: ScenarioReport,
    available: list[ReportScenario],
    colors: dict[str, str],
    rect: tuple[float, float, float, float],
    show_axis: bool,
) -> Any:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
    from pptx.util import Inches

    series = cost_series(report)
    largest = largest_cost(series)
    num_fmt = axis_number_format(largest)
    data = CategoryChartData(number_format="$#,##0")
    data.categories = [neutralize_formula(str(year)) for year in report.years]
    for line in series:
        data.add_series(neutralize_formula(line.name), line.values)
    left, top, width, height = rect
    frame = slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED,
        Inches(left),
        Inches(top),
        Inches(width),
        Inches(height),
        data,
    )
    frame.name = CHART_NAME
    chart = frame.chart
    chart.has_legend = True
    chart.legend.position = XL_LEGEND_POSITION.BOTTOM
    chart.legend.include_in_layout = False
    style_font(chart.font, 10, INK)
    value_axis = chart.value_axis
    value_axis.visible = show_axis
    value_axis.tick_labels.number_format = num_fmt
    value_axis.tick_labels.number_format_is_linked = False
    value_axis.has_major_gridlines = show_axis
    if show_axis:
        value_axis.major_gridlines.format.line.color.rgb = rgb(GRID_GRAY)
    value_axis.format.line.fill.background()
    chart.category_axis.format.line.color.rgb = rgb(AXIS_GRAY)

    plot = chart.plots[0]
    plot.gap_width = 75 if len(series) <= 3 else 55
    # Show direct data labels when bars have enough horizontal room.
    if len(report.years) * len(series) <= 30:
        plot.has_data_labels = True
        labels = plot.data_labels
        labels.position = XL_LABEL_POSITION.OUTSIDE_END
        labels.number_format = num_fmt
        labels.number_format_is_linked = False
        style_font(labels.font, 9 if len(series) <= 2 else 8, INK, bold=True)

    for idx, scenario in enumerate(available):
        plot_series = plot.series[idx]
        plot_series.format.fill.solid()
        plot_series.format.fill.fore_color.rgb = rgb(colors[scenario.scenario_id])
        plot_series.format.line.fill.background()
    return chart


def _cost_overview_two_scenario(
    slide: Any,
    report: ScenarioReport,
    available: list[ReportScenario],
    colors: dict[str, str],
) -> None:
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    _, _, unit_title = money_scale(
        [v for s in cost_series(report) for v in s.values if v is not None]
    )
    _add_box(
        slide,
        MARGIN,
        BODY_TOP,
        CONTENT_W,
        0.32,
        [(f"Retirement Plan Costs Estimate ({unit_title})", 13, INK, True)],
        align=PP_ALIGN.CENTER,
    )
    _add_clustered_cost_chart(
        slide,
        report,
        available,
        colors,
        (MARGIN, BODY_TOP + 0.35, CONTENT_W, 3.35),
        show_axis=False,
    )
    years_n = len(report.years)
    cum_label = f"{years_n}-Year Cumulative Cost" if years_n > 1 else "Total Cost"
    table_top = BODY_TOP + 3.85
    row_h = 0.44
    shape = slide.shapes.add_table(
        1 + len(available),
        3,
        Inches(MARGIN + 0.4),
        Inches(table_top),
        Inches(CONTENT_W - 0.8),
        Inches(row_h * (1 + len(available))),
    )
    shape.name = "table:cost-overview-summary"
    grid = shape.table
    table_w = CONTENT_W - 0.8
    grid.columns[0].width = Inches(2.4)
    grid.columns[1].width = Inches(table_w - 4.8)
    grid.columns[2].width = Inches(2.4)
    grid.rows[0].height = Inches(row_h)
    _style_cell(grid.cell(0, 0), "Design", 10, WHITE, NAVY, bold=True)
    _style_cell(
        grid.cell(0, 1),
        "Description",
        10,
        WHITE,
        NAVY,
        bold=True,
        align=PP_ALIGN.CENTER,
    )
    _style_cell(
        grid.cell(0, 2), cum_label, 10, WHITE, NAVY, bold=True, align=PP_ALIGN.RIGHT
    )
    for idx, scenario in enumerate(available, 1):
        grid.rows[idx].height = Inches(row_h)
        fill = BAND if idx % 2 == 1 else WHITE
        accent = INK if scenario.is_anchor else colors[scenario.scenario_id]
        desc = (
            "Current design"
            if scenario.is_anchor
            else _concise_formula(scenario.design, scenario.design_summary)
        )
        _style_cell(grid.cell(idx, 0), scenario.name, 10, accent, fill, bold=True)
        _style_cell(
            grid.cell(idx, 1), desc, 10, accent, fill, bold=not scenario.is_anchor
        )
        _style_cell(
            grid.cell(idx, 2),
            format_compact_money(scenario.total_employer_cost),
            10,
            accent,
            fill,
            bold=True,
            align=PP_ALIGN.RIGHT,
        )
    note = _basis_note(report)
    if note:
        _add_box(
            slide,
            MARGIN,
            BODY_BOTTOM - 0.32,
            CONTENT_W,
            0.30,
            [(note, 9, MUTED, False)],
            align=PP_ALIGN.CENTER,
        )


def _cost_overview_multi_option(
    slide: Any,
    report: ScenarioReport,
    available: list[ReportScenario],
    colors: dict[str, str],
) -> None:
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    left_w = 4.55
    gap = 0.35
    right_x = MARGIN + left_w + gap
    right_w = CONTENT_W - left_w - gap
    years_n = len(report.years)
    cum_label = f"{years_n}-Year Cost" if years_n > 1 else "Total Cost"

    avail_h = BODY_BOTTOM - BODY_TOP - 0.1
    n_rows = 1 + 2 * len(available)
    header_h = 0.38
    banner_h = min(0.32, (avail_h - header_h) / (2.4 * len(available)))
    detail_h = min(
        0.56, (avail_h - header_h - banner_h * len(available)) / len(available)
    )
    total_h = header_h + (banner_h + detail_h) * len(available)

    shape = slide.shapes.add_table(
        n_rows,
        2,
        Inches(MARGIN),
        Inches(BODY_TOP + 0.05),
        Inches(left_w),
        Inches(total_h),
    )
    shape.name = "table:cost-overview-summary"
    grid = shape.table
    grid.columns[0].width = Inches(left_w - 1.35)
    grid.columns[1].width = Inches(1.35)
    grid.rows[0].height = Inches(header_h)
    _style_cell(grid.cell(0, 0), "Design", 10, WHITE, DARK_HEADER, bold=True)
    _style_cell(
        grid.cell(0, 1),
        cum_label,
        10,
        WHITE,
        DARK_HEADER,
        bold=True,
        align=PP_ALIGN.CENTER,
    )
    font_pt = 9 if len(available) <= 4 else 8
    for idx, scenario in enumerate(available):
        banner_row = 1 + 2 * idx
        detail_row = banner_row + 1
        accent = colors[scenario.scenario_id]
        grid.rows[banner_row].height = Inches(banner_h)
        grid.rows[detail_row].height = Inches(detail_h)
        banner_cell = grid.cell(banner_row, 0)
        banner_cell.merge(grid.cell(banner_row, 1))
        label = f"{scenario.name} (Baseline)" if scenario.is_anchor else scenario.name
        _style_cell(banner_cell, label, font_pt, WHITE, accent, bold=True)
        desc = (
            "Current design"
            if scenario.is_anchor
            else _concise_formula(scenario.design, scenario.design_summary)
        )
        _style_cell(grid.cell(detail_row, 0), desc, font_pt, INK, LIGHT_GRAY)
        _style_cell(
            grid.cell(detail_row, 1),
            format_compact_money(scenario.total_employer_cost),
            font_pt + 1,
            accent,
            LIGHT_GRAY,
            bold=True,
            align=PP_ALIGN.CENTER,
        )

    _, _, unit_title = money_scale(
        [v for s in cost_series(report) for v in s.values if v is not None]
    )
    _add_box(
        slide,
        right_x,
        BODY_TOP + 0.05,
        right_w,
        0.35,
        [(f"Retirement Plan Costs Estimate ({unit_title})", 13, INK, True)],
        align=PP_ALIGN.CENTER,
    )
    note = _basis_note(report)
    chart_h = BODY_BOTTOM - (BODY_TOP + 0.45) - (0.38 if note else 0.05)
    _add_clustered_cost_chart(
        slide,
        report,
        available,
        colors,
        (right_x, BODY_TOP + 0.45, right_w, chart_h),
        show_axis=True,
    )
    if note:
        _add_box(
            slide,
            right_x,
            BODY_BOTTOM - 0.34,
            right_w,
            0.32,
            [(note, 9, MUTED, False)],
            align=PP_ALIGN.CENTER,
        )


# --------------------------------------------------------------------------
# Slide 7: Cost Increase / Decrease vs. Baseline (with bold Total row)
# --------------------------------------------------------------------------
def add_cost_variance_slide(
    deck: Any, report: ScenarioReport, new_slide: NewSlideFn
) -> None:
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    if not report.is_comparison or not report.anchor.available:
        return
    alternatives = [s for s in report.scenarios if not s.is_anchor and s.available]
    if not alternatives:
        return
    colors = scenario_color_map(report.scenarios)
    diffs = [
        y.difference_from_anchor
        for s in alternatives
        for y in s.years
        if y.difference_from_anchor is not None
    ]
    if not diffs:
        return
    scale, suffix, unit_title = money_scale(diffs)

    by_year = [
        {y.year: y.difference_from_anchor for y in s.years} for s in alternatives
    ]
    year_rows = [
        (
            str(yr),
            [
                format_scaled_money(m.get(yr), scale, suffix, decimals=1, parens=True)
                for m in by_year
            ],
        )
        for yr in report.years
    ]
    total_row = (
        "Total",
        [
            format_scaled_money(
                s.total_difference_from_anchor, scale, suffix, decimals=1, parens=True
            )
            for s in alternatives
        ],
    )
    all_rows = [*year_rows, total_row]

    max_per_slide = 11
    pages = [
        all_rows[i : i + max_per_slide] for i in range(0, len(all_rows), max_per_slide)
    ]
    for page_idx, page_rows in enumerate(pages):
        title = "Plan Design Costs: Variance vs. Baseline" + (
            " (continued)" if page_idx else ""
        )
        slide = new_slide(deck, report, title, None)
        _add_box(
            slide,
            MARGIN,
            BODY_TOP,
            CONTENT_W,
            0.35,
            [
                (
                    f"Cost Increase / (Decrease) ({unit_title}) as compared to "
                    f"{report.anchor.name}",
                    12,
                    INK,
                    False,
                )
            ],
        )
        n_cols = 1 + len(alternatives)
        table_w = min(CONTENT_W, 2.2 + 2.8 * len(alternatives))
        header_h = 0.72
        row_h = min(0.42, (BODY_BOTTOM - (BODY_TOP + 0.45) - header_h) / len(page_rows))
        shape = slide.shapes.add_table(
            1 + len(page_rows),
            n_cols,
            Inches(MARGIN),
            Inches(BODY_TOP + 0.42),
            Inches(table_w),
            Inches(header_h + row_h * len(page_rows)),
        )
        shape.name = "table:cost-variance-summary"
        grid = shape.table
        first_w = 1.65
        col_w = (table_w - first_w) / len(alternatives)
        grid.columns[0].width = Inches(first_w)
        grid.rows[0].height = Inches(header_h)
        _style_cell(grid.cell(0, 0), "Year", 10, WHITE, DARK_HEADER, bold=True)
        for c_idx, alt in enumerate(alternatives, 1):
            grid.columns[c_idx].width = Inches(col_w)
            subtitle = _concise_formula(alt.design, alt.design_summary)
            header_text = f"{alt.name}\n{subtitle}" if len(subtitle) <= 38 else alt.name
            _style_cell(
                grid.cell(0, c_idx),
                header_text,
                9,
                WHITE,
                colors[alt.scenario_id],
                bold=True,
                align=PP_ALIGN.CENTER,
            )
        for r_idx, (yr_label, vals) in enumerate(page_rows, 1):
            grid.rows[r_idx].height = Inches(row_h)
            is_total = yr_label == "Total"
            fill = GRID_GRAY if is_total else (BAND if r_idx % 2 == 1 else WHITE)
            _style_cell(grid.cell(r_idx, 0), yr_label, 10, INK, fill, bold=True)
            for c_idx, val in enumerate(vals, 1):
                _style_cell(
                    grid.cell(r_idx, c_idx),
                    val,
                    10,
                    INK,
                    fill,
                    bold=is_total,
                    align=PP_ALIGN.CENTER,
                )


# --------------------------------------------------------------------------
# Slide 8 & 9: Forfeiture Offsets & Net Cost Impact Slides
# --------------------------------------------------------------------------
def add_forfeiture_slides(
    deck: Any, report: ScenarioReport, new_slide: NewSlideFn
) -> None:
    basis = report.view_basis
    if basis is None or basis.cost_view != "net":
        return
    available = [s for s in report.scenarios if s.available]
    has_offsets = any(
        y.forfeiture_offset is not None for s in available for y in s.years
    )
    if not has_offsets:
        return
    _add_forfeiture_by_year_slide(deck, report, available, new_slide)
    _add_net_cost_impact_slide(deck, report, available, new_slide)


def _add_forfeiture_by_year_slide(
    deck: Any,
    report: ScenarioReport,
    available: list[ReportScenario],
    new_slide: NewSlideFn,
) -> None:
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    basis = report.view_basis
    schedule_name = (
        basis.vesting_schedule_label if basis else None
    ) or "selected vesting"
    policy_name = (
        basis.forfeiture_policy_label if basis else None
    ) or "selected policy"
    slide = new_slide(deck, report, "Forfeiture Offsets by Year", None)
    _add_box(
        slide,
        MARGIN,
        BODY_TOP,
        CONTENT_W,
        0.38,
        [
            (
                f"Projected annual forfeiture offsets under {schedule_name} "
                f"({policy_name}).",
                12,
                INK,
                False,
            )
        ],
    )
    years = report.years
    cols = ["Scenario", *[str(y) for y in years], "Total"]
    header_h = 0.45
    row_h = min(0.46, (BODY_BOTTOM - (BODY_TOP + 0.48) - header_h) / len(available))
    shape = slide.shapes.add_table(
        1 + len(available),
        len(cols),
        Inches(MARGIN),
        Inches(BODY_TOP + 0.45),
        Inches(CONTENT_W),
        Inches(header_h + row_h * len(available)),
    )
    shape.name = "table:forfeiture-offsets"
    grid = shape.table
    first_w = 2.4
    rest_w = (CONTENT_W - first_w) / (len(cols) - 1)
    grid.columns[0].width = Inches(first_w)
    grid.rows[0].height = Inches(header_h)
    _style_cell(grid.cell(0, 0), "Scenario", 10, WHITE, NAVY, bold=True)
    for c_idx, label in enumerate(cols[1:], 1):
        grid.columns[c_idx].width = Inches(rest_w)
        _style_cell(
            grid.cell(0, c_idx),
            label,
            10,
            WHITE,
            NAVY,
            bold=True,
            align=PP_ALIGN.CENTER,
        )
    font_pt = 10 if len(years) <= 6 else 8
    for r_idx, scenario in enumerate(available, 1):
        grid.rows[r_idx].height = Inches(row_h)
        fill = BAND if r_idx % 2 == 1 else WHITE
        _style_cell(grid.cell(r_idx, 0), scenario.name, font_pt, INK, fill, bold=True)
        by_year = {y.year: y.forfeiture_offset for y in scenario.years}
        for c_idx, yr in enumerate(years, 1):
            val = by_year.get(yr)
            text = format_compact_money(val) if val is not None else "—"
            _style_cell(
                grid.cell(r_idx, c_idx),
                text,
                font_pt,
                INK,
                fill,
                align=PP_ALIGN.CENTER,
            )
        _style_cell(
            grid.cell(r_idx, len(cols) - 1),
            format_compact_money(scenario.total_forfeiture_offset),
            font_pt,
            INK,
            fill,
            bold=True,
            align=PP_ALIGN.CENTER,
        )


def _add_net_cost_impact_slide(
    deck: Any,
    report: ScenarioReport,
    available: list[ReportScenario],
    new_slide: NewSlideFn,
) -> None:
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches

    basis = report.view_basis
    schedule_name = (
        basis.vesting_schedule_label if basis else None
    ) or "selected vesting"
    slide = new_slide(deck, report, "Net Cost Impact Summary", None)
    horizon = (
        f"{report.years[0]}–{report.years[-1]}"
        if len(report.years) > 1
        else str(report.years[0]) if report.years else "horizon"
    )
    _add_box(
        slide,
        MARGIN,
        BODY_TOP,
        CONTENT_W,
        0.38,
        [
            (
                f"Cumulative cost impact ({horizon}) relative to {report.anchor.name}, "
                f"reflecting {schedule_name} forfeitures.",
                12,
                INK,
                False,
            )
        ],
    )
    vals = [
        v
        for s in available
        for v in (
            s.total_difference_from_anchor,
            s.total_forfeiture_offset,
            s.total_net_difference_from_anchor,
        )
        if v is not None
    ]
    scale, suffix, _ = money_scale(vals)
    headers = [
        "Scenario",
        "Gross Cost vs. Baseline",
        "Forfeiture Offset",
        "Net Cost vs. Baseline",
    ]
    header_h = 0.56
    row_h = min(0.50, (BODY_BOTTOM - (BODY_TOP + 0.48) - header_h) / len(available))
    table_w = min(CONTENT_W, 10.6)
    shape = slide.shapes.add_table(
        1 + len(available),
        4,
        Inches(MARGIN),
        Inches(BODY_TOP + 0.46),
        Inches(table_w),
        Inches(header_h + row_h * len(available)),
    )
    shape.name = "table:net-cost-impact"
    grid = shape.table
    widths = [2.8, 2.6, 2.4, 2.8]
    grid.rows[0].height = Inches(header_h)
    for c_idx, (hdr, cw) in enumerate(zip(headers, widths)):
        grid.columns[c_idx].width = Inches(cw)
        _style_cell(
            grid.cell(0, c_idx),
            hdr,
            10,
            WHITE,
            NAVY,
            bold=True,
            align=PP_ALIGN.LEFT if c_idx == 0 else PP_ALIGN.CENTER,
        )
    for r_idx, scenario in enumerate(available, 1):
        grid.rows[r_idx].height = Inches(row_h)
        fill = BAND if r_idx % 2 == 1 else WHITE
        gross_diff = (
            "—"
            if scenario.is_anchor
            else format_scaled_money(
                scenario.total_difference_from_anchor, scale, suffix, parens=True
            )
        )
        offset_str = format_scaled_money(
            scenario.total_forfeiture_offset, scale, suffix
        )
        net_str = (
            "—"
            if scenario.is_anchor
            else format_scaled_money(
                scenario.total_net_difference_from_anchor, scale, suffix, parens=True
            )
        )
        _style_cell(grid.cell(r_idx, 0), scenario.name, 10, INK, fill, bold=True)
        _style_cell(
            grid.cell(r_idx, 1), gross_diff, 10, INK, fill, align=PP_ALIGN.CENTER
        )
        _style_cell(
            grid.cell(r_idx, 2), offset_str, 10, INK, fill, align=PP_ALIGN.CENTER
        )
        _style_cell(
            grid.cell(r_idx, 3),
            net_str,
            10,
            INK,
            fill,
            bold=True,
            align=PP_ALIGN.CENTER,
        )
