"""
Analyze command for PlanAlign Engine CLI

Rich-formatted analysis commands with terminal-based visualizations
for simulation results and workforce trends.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime

import typer
from rich.console import Console
from rich.table import Table
from rich.progress import BarColumn, Progress, TextColumn

from ..integration.orchestrator_wrapper import OrchestratorWrapper
from ..ui.progress import show_error_message, show_success_message, show_warning_message
from ..utils.config_helpers import find_default_config
from planalign_core.spreadsheet_safety import neutralize_formula
from planalign_orchestrator.excel_exporter import ExcelExporter
from planalign_orchestrator.config import get_database_path

console = Console()
analyze_command = typer.Typer()


@analyze_command.callback()
def analyze_main():
    """📊 Analyze simulation results with Rich tables and terminal-based visualizations."""
    pass


@analyze_command.command("workforce")
def analyze_workforce(
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Path to simulation config YAML"
    ),
    database: Optional[str] = typer.Option(
        None, "--database", help="Path to DuckDB database file"
    ),
    start_year: Optional[int] = typer.Option(
        None, "--start-year", help="Start year for analysis"
    ),
    end_year: Optional[int] = typer.Option(
        None, "--end-year", help="End year for analysis"
    ),
    trend: bool = typer.Option(False, "--trend", help="Show detailed trend analysis"),
    export: Optional[str] = typer.Option(
        None, "--export", help="Export format (excel, csv)"
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show detailed output"),
):
    """
    Analyze workforce trends and metrics with Rich terminal visualizations.

    [dim]Examples:[/dim]
        planwise analyze workforce --trend           # Show detailed trends
        planwise analyze workforce --export excel    # Generate Excel report
        planwise analyze workforce --start-year 2025 --end-year 2027
    """
    try:
        console.print("📊 [bold blue]Workforce Analysis[/bold blue]")

        # Setup paths
        config_path = Path(config) if config else find_default_config()
        db_path = Path(database) if database else get_database_path()

        if verbose:
            console.print(f"📁 [dim]Database: {db_path}[/dim]")
            console.print(f"⚙️  [dim]Config: {config_path}[/dim]")

        # Initialize wrapper
        wrapper = OrchestratorWrapper(config_path, db_path, verbose=verbose)

        # Check database exists
        if not db_path.exists():
            show_error_message(f"Database not found: {db_path}")
            show_warning_message("Run a simulation first: planwise simulate 2025")
            raise typer.Exit(1)

        # Get workforce data
        workforce_data = _get_workforce_data(wrapper, start_year, end_year, verbose)

        if not workforce_data:
            show_warning_message("No workforce data found in database")
            show_warning_message("Run a simulation first: planwise simulate 2025-2027")
            raise typer.Exit(1)

        # Display analysis
        _display_workforce_overview(workforce_data, verbose)

        if trend:
            _display_workforce_trends(workforce_data, verbose)
            _display_department_analysis(workforce_data, verbose)

        # Export if requested
        if export:
            _export_workforce_analysis(workforce_data, export, wrapper)

        show_success_message("Workforce analysis completed")
        return 0

    except Exception as e:
        show_error_message(f"Analysis failed: {e}")
        if verbose:
            import traceback

            console.print(f"[dim]{traceback.format_exc()}[/dim]")
        raise typer.Exit(1)


@analyze_command.command("events")
def analyze_events(
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Path to simulation config YAML"
    ),
    database: Optional[str] = typer.Option(
        None, "--database", help="Path to DuckDB database file"
    ),
    year: Optional[int] = typer.Option(None, "--year", help="Specific year to analyze"),
    event_type: Optional[str] = typer.Option(
        None,
        "--type",
        help="Event type to analyze (hire, termination, promotion, raise)",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show detailed output"),
):
    """
    Analyze workforce events with Rich formatted tables and statistics.

    [dim]Examples:[/dim]
        planwise analyze events --year 2025          # Events for specific year
        planwise analyze events --type hire          # All hiring events
        planwise analyze events --type termination --verbose  # Detailed termination analysis
    """
    try:
        console.print("📈 [bold blue]Event Analysis[/bold blue]")

        # Setup paths
        config_path = Path(config) if config else find_default_config()
        db_path = Path(database) if database else get_database_path()

        # Initialize wrapper
        wrapper = OrchestratorWrapper(config_path, db_path, verbose=verbose)

        # Get event data
        event_data = _get_event_data(wrapper, year, event_type)

        if not event_data:
            show_warning_message("No event data found")
            raise typer.Exit(1)

        # Display analysis
        _display_event_summary(event_data, verbose)
        _display_event_trends(event_data, verbose)

        show_success_message("Event analysis completed")
        return 0

    except Exception as e:
        show_error_message(f"Event analysis failed: {e}")
        raise typer.Exit(1)


@analyze_command.command("scenario")
def analyze_scenario(
    scenario_name: str = typer.Argument(..., help="Scenario name to analyze"),
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace ID"
    ),
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Path to simulation config YAML"
    ),
    compare: Optional[str] = typer.Option(
        None, "--compare", help="Compare with another scenario"
    ),
    export: Optional[str] = typer.Option(
        None, "--export", help="Export format (json, html, pdf, pptx)"
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show detailed output"),
):
    """
    Analyze specific scenario results with executive summary dashboard.

    [dim]Examples:[/dim]
        planwise analyze scenario baseline           # Baseline scenario analysis
        planwise analyze scenario high_growth --compare baseline  # Scenario comparison
        planwise analyze scenario baseline --export excel  # Generate executive report
    """
    try:
        console.print(f"🎯 [bold blue]Scenario Analysis: {scenario_name}[/bold blue]")

        from planalign_api.config import get_settings
        from planalign_api.services.report_service import (
            build_scenario_report,
            render_report,
        )
        from planalign_api.storage.workspace_storage import WorkspaceStorage

        if not workspace:
            raise typer.BadParameter("--workspace is required for scenario analysis")
        storage = WorkspaceStorage(get_settings().workspaces_root)
        report = build_scenario_report(
            storage,
            workspace,
            scenario_name,
            [compare] if compare else None,
        )
        if export:
            if export == "json":
                console.print_json(data=report.model_dump(mode="json"))
            elif export in {"html", "pdf", "pptx"}:
                output = report_filename(scenario_name, export)
                render_report(report, output, export)
                console.print(f"Report written to {output}")
            else:
                raise typer.BadParameter("export must be json, html, pdf, or pptx")
        else:
            table = Table(title=f"Scenario analysis: {report.title}")
            table.add_column("Year")
            table.add_column("Employer cost", justify="right")
            table.add_column("% of capped pay", justify="right")
            table.add_column("Participation", justify="right")
            table.add_column("Avg deferral", justify="right")
            for item in report.anchor.years:
                table.add_row(
                    str(item.year),
                    _fmt(item.employer_cost, "${:,.0f}"),
                    _fmt(item.cost_pct_of_capped_pay, "{:.2f}%"),
                    _fmt(item.participation_rate, "{:.1f}%"),
                    _fmt(item.average_deferral_rate, "{:.1f}%"),
                )
            console.print(table)
            for warning in report.warnings:
                show_warning_message(warning.message)
        return 0

    except Exception as e:
        show_error_message(f"Scenario analysis failed: {e}")
        raise typer.Exit(1)


_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]")


def report_filename(scenario_name: str, extension: str) -> Path:
    """A single plain file name in the current folder for a scenario report.

    Characters outside letters, digits, ``.``, ``_`` and ``-`` become ``_``;
    the report itself still shows the scenario's real name.
    """
    stem = _UNSAFE_FILENAME_CHARS.sub("_", scenario_name)[:64].strip(".")
    return Path(f"{stem or 'scenario'}-analysis.{extension}")


def _fmt(value: Optional[float], pattern: str) -> str:
    return "Unavailable" if value is None else pattern.format(value)


def _year_filter(
    start_year: Optional[int], end_year: Optional[int]
) -> Tuple[str, List[int]]:
    """A simulation_year condition and its bound values."""
    if start_year and end_year:
        return "simulation_year BETWEEN ? AND ?", [start_year, end_year]
    if start_year:
        return "simulation_year >= ?", [start_year]
    if end_year:
        return "simulation_year <= ?", [end_year]
    return "1=1", []


def _get_workforce_data(
    wrapper: OrchestratorWrapper,
    start_year: Optional[int],
    end_year: Optional[int],
    verbose: bool = False,
) -> List[Dict[str, Any]]:
    """Query workforce snapshot data from database."""
    try:
        with wrapper.db.get_connection() as conn:
            # Determine year range
            year_filter, params = _year_filter(start_year, end_year)

            if verbose:
                console.print(f"[dim]Year filter: {year_filter}[/dim]")

            query = f"""
            SELECT
                simulation_year,
                COUNT(*) as total_employees,
                COUNT(CASE WHEN employment_status = 'active' THEN 1 END) as active_employees,
                COUNT(CASE WHEN employment_status = 'terminated' THEN 1 END) as terminated_employees,
                COUNT(CASE WHEN is_enrolled_flag = true THEN 1 END) as enrolled_employees,
                ROUND(AVG(current_compensation), 0) as avg_compensation,
                ROUND(SUM(current_compensation), 0) as total_compensation,
                ROUND(AVG(current_age), 1) as avg_age,
                ROUND(AVG(current_tenure), 1) as avg_tenure
            FROM fct_workforce_snapshot
            WHERE {year_filter}
            GROUP BY simulation_year
            ORDER BY simulation_year
            """

            result = conn.execute(query, params).fetchall()

            # Convert to list of dictionaries
            columns = [
                "simulation_year",
                "total_employees",
                "active_employees",
                "terminated_employees",
                "enrolled_employees",
                "avg_compensation",
                "total_compensation",
                "avg_age",
                "avg_tenure",
            ]

            return [dict(zip(columns, row)) for row in result]

    except Exception as e:
        console.print(f"[red]Error querying workforce data: {e}[/red]")
        return []


def _get_event_data(
    wrapper: OrchestratorWrapper, year: Optional[int], event_type: Optional[str]
) -> List[Dict[str, Any]]:
    """Query event data from database."""
    try:
        with wrapper.db.get_connection() as conn:
            # Build where clause
            conditions = []
            params: List[Any] = []
            if year:
                conditions.append("simulation_year = ?")
                params.append(year)
            if event_type:
                conditions.append("event_type = ?")
                params.append(event_type)

            where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""

            query = f"""
            SELECT
                simulation_year,
                event_type,
                COUNT(*) as event_count,
                COUNT(DISTINCT employee_id) as unique_employees
            FROM fct_yearly_events
            {where_clause}
            GROUP BY simulation_year, event_type
            ORDER BY simulation_year, event_type
            """

            result = conn.execute(query, params).fetchall()

            columns = [
                "simulation_year",
                "event_type",
                "event_count",
                "unique_employees",
            ]
            return [dict(zip(columns, row)) for row in result]

    except Exception as e:
        console.print(f"[red]Error querying event data: {e}[/red]")
        return []


def _display_workforce_overview(workforce_data: List[Dict[str, Any]], verbose: bool):
    """Display workforce overview with Rich tables."""
    if not workforce_data:
        return

    console.print("\n📊 [bold]Workforce Overview[/bold]")

    # Create summary table
    table = Table(title="Workforce Summary by Year", show_header=True)
    table.add_column("Year", style="bold cyan")
    table.add_column("Total Employees", style="green")
    table.add_column("Active", style="green")
    table.add_column("Enrolled", style="blue")
    table.add_column("Growth", style="yellow")
    table.add_column("Avg Compensation", style="magenta")

    previous_count = None
    for data in workforce_data:
        year = str(data["simulation_year"])
        total = f"{data['total_employees']:,}"
        active = f"{data['active_employees']:,}"
        enrolled = f"{data['enrolled_employees']:,}"

        # Calculate growth
        if previous_count:
            growth = data["total_employees"] - previous_count
            growth_pct = (growth / previous_count) * 100
            growth_str = (
                f"+{growth} (+{growth_pct:.1f}%)"
                if growth > 0
                else f"{growth} ({growth_pct:.1f}%)"
            )
        else:
            growth_str = "Baseline"

        avg_comp = f"${data['avg_compensation']:,}"

        table.add_row(year, total, active, enrolled, growth_str, avg_comp)
        previous_count = data["total_employees"]

    console.print(table)


def _display_workforce_trends(workforce_data: List[Dict[str, Any]], verbose: bool):
    """Display workforce trends with terminal-based visualization."""
    if len(workforce_data) < 2:
        return

    console.print("\n📈 [bold]Workforce Growth Trends[/bold]")

    # Calculate growth rates
    growth_rates = []
    for i in range(1, len(workforce_data)):
        current = workforce_data[i]["total_employees"]
        previous = workforce_data[i - 1]["total_employees"]
        growth_rate = ((current - previous) / previous) * 100
        growth_rates.append(
            {
                "year": workforce_data[i]["simulation_year"],
                "growth_rate": growth_rate,
                "absolute_growth": current - previous,
            }
        )

    # Create trend visualization using Rich progress bars
    console.print("\n🎯 [bold]Annual Growth Rates[/bold]")

    with Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(complete_style="green", finished_style="blue"),
        TextColumn("[green]{task.completed:.1f}%"),
        console=console,
        transient=False,
    ) as progress:
        # Normalize growth rates for visualization (0-100 scale)
        max_rate = max(abs(g["growth_rate"]) for g in growth_rates)
        if max_rate > 0:
            for growth in growth_rates:
                rate = growth["growth_rate"]
                normalized_rate = abs(rate) / max_rate * 100

                task = progress.add_task(
                    f"Year {growth['year']}: {growth['absolute_growth']:+,} employees",
                    total=100,
                )
                progress.update(task, completed=normalized_rate)


def _display_department_analysis(workforce_data: List[Dict[str, Any]], verbose: bool):
    """Display employment status and enrollment analysis."""
    if not workforce_data:
        return

    console.print("\n👥 [bold]Employment & Enrollment Analysis[/bold]")

    # Get latest year data
    latest_data = workforce_data[-1]

    # Create employment status breakdown
    status_table = Table(
        title=f"Employment Status - Year {latest_data['simulation_year']}",
        show_header=True,
    )
    status_table.add_column("Category", style="bold")
    status_table.add_column("Count", style="green")
    status_table.add_column("% of Total", style="blue")
    status_table.add_column("Visual", style="cyan")

    total_employees = latest_data["total_employees"]

    categories = [
        ("Active Employees", latest_data["active_employees"]),
        ("Terminated Employees", latest_data["terminated_employees"]),
        ("Enrolled in DC Plan", latest_data["enrolled_employees"]),
    ]

    for category_name, count in categories:
        if count > 0:
            percentage = (count / total_employees) * 100
            # Create simple bar visualization
            bar_length = int(percentage / 2)  # Scale down for terminal
            bar = "█" * bar_length + "░" * (50 - bar_length)

            status_table.add_row(
                category_name,
                f"{count:,}",
                f"{percentage:.1f}%",
                bar[:25],  # Truncate for display
            )

    console.print(status_table)

    # Add workforce demographics
    console.print(
        f"\n📊 [bold]Workforce Demographics - Year {latest_data['simulation_year']}[/bold]"
    )
    demo_table = Table(show_header=True)
    demo_table.add_column("Metric", style="bold cyan")
    demo_table.add_column("Value", style="green")

    demo_table.add_row("Average Age", f"{latest_data['avg_age']:.1f} years")
    demo_table.add_row("Average Tenure", f"{latest_data['avg_tenure']:.1f} years")
    demo_table.add_row("Average Compensation", f"${latest_data['avg_compensation']:,}")
    demo_table.add_row(
        "Total Compensation", f"${latest_data['total_compensation'] / 1_000_000:.1f}M"
    )

    # Calculate enrollment rate
    if latest_data["active_employees"] > 0:
        enrollment_rate = (
            latest_data["enrolled_employees"] / latest_data["active_employees"]
        ) * 100
        demo_table.add_row("DC Plan Enrollment Rate", f"{enrollment_rate:.1f}%")

    console.print(demo_table)


def _display_event_summary(event_data: List[Dict[str, Any]], verbose: bool):
    """Display event summary with Rich formatting."""
    if not event_data:
        return

    console.print("\n📋 [bold]Event Summary[/bold]")

    # Create event summary table
    table = Table(title="Event Analysis", show_header=True)
    table.add_column("Year", style="bold cyan")
    table.add_column("Event Type", style="bold")
    table.add_column("Count", style="green")
    table.add_column("Unique Employees", style="blue")

    for data in event_data:
        table.add_row(
            str(data["simulation_year"]),
            data["event_type"].title(),
            f"{data['event_count']:,}",
            f"{data['unique_employees']:,}",
        )

    console.print(table)


def _display_event_trends(event_data: List[Dict[str, Any]], verbose: bool):
    """Display event trends visualization."""
    # Group by event type for trend analysis
    event_types: Dict[str, List[Dict[str, Any]]] = {}
    for data in event_data:
        event_type = data["event_type"]
        if event_type not in event_types:
            event_types[event_type] = []
        event_types[event_type].append(data)

    console.print("\n📊 [bold]Event Trends by Type[/bold]")

    for event_type, events in event_types.items():
        if len(events) > 1:
            console.print(f"\n🔍 [cyan]{event_type.title()} Events[/cyan]")

            # Simple trend indicator
            first_count = events[0]["event_count"]
            last_count = events[-1]["event_count"]

            if last_count > first_count:
                trend = "📈 Increasing"
            elif last_count < first_count:
                trend = "📉 Decreasing"
            else:
                trend = "➡️  Stable"

            console.print(f"   Trend: {trend} ({first_count:,} → {last_count:,})")


def _export_workforce_analysis(
    workforce_data: List[Dict[str, Any]], format: str, wrapper: OrchestratorWrapper
):
    """Export workforce analysis to specified format."""
    try:
        console.print(
            f"\n📁 [bold blue]Exporting workforce analysis to {format.upper()}[/bold blue]"
        )

        # Create output directory
        output_dir = (
            Path("var/outputs")
            / f"workforce_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        )
        output_dir.mkdir(parents=True, exist_ok=True)

        # Initialize ExcelExporter
        exporter = ExcelExporter(wrapper.db)

        # Create mock config for ExcelExporter interface
        class MockSimulation:
            def __init__(self):
                self.target_growth_rate = 0.03

        class MockCompensation:
            def __init__(self):
                self.cola_rate = 0.025
                self.merit_budget = 0.035

        class MockConfig:
            def __init__(self):
                self.start_year = (
                    min(data["simulation_year"] for data in workforce_data)
                    if workforce_data
                    else 2025
                )
                self.end_year = (
                    max(data["simulation_year"] for data in workforce_data)
                    if workforce_data
                    else 2025
                )
                self.scenario_id = "workforce_analysis"
                self.simulation = MockSimulation()
                self.compensation = MockCompensation()

        config = MockConfig()

        # Export using the existing ExcelExporter
        export_path = exporter.export_scenario_results(
            scenario_name="workforce_analysis",
            output_dir=output_dir,
            config=config,
            seed=12345,  # Mock seed for analysis export
            export_format=format.lower(),
        )

        console.print(f"   ✅ Analysis exported to: [green]{export_path}[/green]")
        console.print("   📊 Contains: workforce snapshots, event data, and metadata")

    except Exception as e:
        show_error_message(f"Export failed: {e}")
        if hasattr(console, "print_exception"):
            console.print_exception()


@analyze_command.command("cost")
def analyze_cost(
    database: List[str] = typer.Option(
        [],
        "--database",
        help=(
            "Path to a scenario DuckDB file. Repeat to compare scenarios "
            "(default: DATABASE_PATH, else dbt/simulation.duckdb)"
        ),
    ),
    vesting_schedule: str = typer.Option(
        "graded_5_year",
        "--vesting-schedule",
        help="Vesting schedule to project forfeitures under",
    ),
    forfeiture_policy: str = typer.Option(
        "offset_employer_contributions",
        "--forfeiture-policy",
        help=(
            "offset_employer_contributions | pay_plan_expenses | "
            "reallocate_to_participants (the last one applies no employer offset)"
        ),
    ),
    require_hours_credit: bool = typer.Option(
        False,
        "--require-hours-credit",
        help="Require the hours threshold for vesting credit",
    ),
    hours_threshold: int = typer.Option(
        1000, "--hours-threshold", help="Minimum annual hours for vesting credit"
    ),
    export: Optional[str] = typer.Option(
        None, "--export", help="Export format (excel)"
    ),
    output: Optional[str] = typer.Option(
        None, "--output", help="Output path for --export excel"
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show detailed output"),
):
    """
    Employer cost per year, gross and net of forfeitures (issue #444).

    Uses the same shared cost function as PlanAlign Studio's Cost Comparison
    page and the Excel export, so the three surfaces cannot disagree.

    [dim]Examples:[/dim]
        planalign analyze cost --database iso.duckdb
        planalign analyze cost --database a.duckdb --database b.duckdb --export excel
        planalign analyze cost --forfeiture-policy reallocate_to_participants
    """
    try:
        console.print("💰 [bold blue]Employer Cost (net of forfeitures)[/bold blue]")

        series = _build_cost_series(
            database,
            vesting_schedule,
            forfeiture_policy,
            require_hours_credit,
            hours_threshold,
            verbose,
        )
        for item in series:
            _display_cost_series(item)

        if export:
            if export.lower() != "excel":
                raise typer.BadParameter("export must be 'excel'")
            path = _export_cost_excel(series, output)
            console.print(f"   ✅ Cost workbook written to: [green]{path}[/green]")

        show_success_message("Employer cost analysis completed")
        return 0

    except typer.BadParameter:
        raise
    except typer.Exit:
        raise
    except Exception as e:
        show_error_message(f"Cost analysis failed: {e}")
        if verbose:
            import traceback

            console.print(f"[dim]{traceback.format_exc()}[/dim]")
        raise typer.Exit(1)


def _resolve_schedule(schedule_type: str, require_hours: bool, hours_threshold: int):
    """Build the vesting schedule config, failing loudly on an unknown name."""
    from planalign_api.models.vesting import VestingScheduleConfig, VestingScheduleType
    from planalign_api.services.vesting_service import SCHEDULE_INFO

    try:
        resolved = VestingScheduleType(schedule_type)
    except ValueError:
        valid = ", ".join(item.value for item in VestingScheduleType)
        raise typer.BadParameter(f"Unknown vesting schedule. Choose one of: {valid}")

    return VestingScheduleConfig(
        schedule_type=resolved,
        name=SCHEDULE_INFO[resolved].name,
        require_hours_credit=require_hours,
        hours_threshold=hours_threshold,
    )


def _resolve_policy(policy: str):
    """Parse the forfeiture policy, failing loudly on an unknown name."""
    from planalign_api.models.employer_cost import ForfeiturePolicy

    try:
        return ForfeiturePolicy(policy)
    except ValueError:
        valid = ", ".join(item.value for item in ForfeiturePolicy)
        raise typer.BadParameter(f"Unknown forfeiture policy. Choose one of: {valid}")


def _build_cost_series(
    databases: List[str],
    vesting_schedule: str,
    forfeiture_policy: str,
    require_hours_credit: bool,
    hours_threshold: int,
    verbose: bool,
) -> List[Any]:
    """Read every requested database through the shared cost function."""
    import duckdb

    from planalign_api.services.employer_cost_service import compute_employer_cost

    schedule = _resolve_schedule(
        vesting_schedule, require_hours_credit, hours_threshold
    )
    policy = _resolve_policy(forfeiture_policy)

    paths = [Path(item) for item in databases] or [get_database_path()]
    series = []
    for path in paths:
        if not path.exists():
            show_error_message(f"Database not found: {path}")
            raise typer.Exit(1)
        if verbose:
            console.print(f"📁 [dim]Reading {path}[/dim]")

        conn = duckdb.connect(str(path), read_only=True)
        try:
            result = compute_employer_cost(
                conn,
                scenario_id=path.stem,
                scenario_name=path.stem,
                schedule=schedule,
                policy=policy,
            )
        finally:
            conn.close()

        if result is None:
            show_warning_message(f"No simulation years in {path}; skipping")
            continue
        series.append(result)

    if not series:
        show_warning_message("No scenario produced employer cost data")
        raise typer.Exit(1)
    return series


def _display_cost_series(series: Any) -> None:
    """Print one scenario's gross / offset / net table with horizon totals."""
    from planalign_api.models.employer_cost import POLICY_DESCRIPTIONS

    table = Table(
        title=(
            f"{series.scenario_name} — {series.schedule_name} vesting, "
            f"{series.forfeiture_policy.value}"
        )
    )
    table.add_column("Year")
    table.add_column("Gross match", justify="right")
    table.add_column("Gross core", justify="right")
    table.add_column("Gross cost", justify="right")
    table.add_column("Forfeiture offset", justify="right")
    table.add_column("Net cost", justify="right")
    table.add_column("Net % of comp", justify="right")

    for row in series.years:
        if row.offset_basis_available:
            # A $0 offset under reallocate_to_participants is a real measured
            # zero, not a missing one, so it reads as $0 rather than -$0.
            applied = row.forfeiture_offset_applied
            offset = "$0" if applied == 0 else f"-${applied:,.0f}"
            net = f"${row.net_employer_cost:,.0f}"
            net_pct = f"{row.net_cost_pct_of_compensation:.2f}%"
        else:
            # Never a $0 offset: an unmeasurable year is reported as gross only.
            offset = "n/a"
            net = "gross only"
            net_pct = "--"
        table.add_row(
            str(row.simulation_year),
            f"${row.gross_employer_match:,.0f}",
            f"${row.gross_employer_core:,.0f}",
            f"${row.gross_employer_cost:,.0f}",
            offset,
            net,
            net_pct,
        )

    table.add_section()
    table.add_row(
        "Horizon",
        "",
        "",
        f"${series.total_gross_employer_cost:,.0f}",
        (
            "$0"
            if series.total_forfeiture_offset == 0
            else f"-${series.total_forfeiture_offset:,.0f}"
        ),
        f"${series.total_net_employer_cost:,.0f}",
        "",
        style="bold",
    )
    console.print(table)
    console.print(f"[dim]{POLICY_DESCRIPTIONS[series.forfeiture_policy]}[/dim]")
    if series.years_without_offset_basis:
        missing = ", ".join(str(year) for year in series.years_without_offset_basis)
        console.print(
            f"[dim]No measurable forfeiture offset for {missing}; those years "
            "contribute their gross cost to the horizon total unchanged.[/dim]"
        )


_INVALID_SHEET_CHARS_RE = re.compile(r"[\[\]:*?/\\]")


def _cost_sheet_name(scenario_name: str) -> str:
    """Excel caps sheet names at 31 characters and rejects []:*?/\\."""
    cleaned = _INVALID_SHEET_CHARS_RE.sub("_", scenario_name).strip().strip("'")
    return f"Cost_{cleaned}"[:31]


def _export_cost_excel(series: List[Any], output: Optional[str]) -> Path:
    """Write a cost summary sheet per scenario plus a cross-scenario net sheet."""
    import pandas as pd

    path = (
        Path(output)
        if output
        else Path(f"var/reports/employer_cost_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
    )
    path.parent.mkdir(parents=True, exist_ok=True)

    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for item in series:
            rows = [
                {
                    "Year": row.simulation_year,
                    "Gross employer match": float(row.gross_employer_match),
                    "Gross employer core": float(row.gross_employer_core),
                    "Gross employer cost": float(row.gross_employer_cost),
                    "Total compensation": float(row.total_compensation),
                    "Forfeitures generated": (
                        float(row.forfeitures_generated)
                        if row.forfeitures_generated is not None
                        else None
                    ),
                    "Forfeiture offset applied": (
                        float(row.forfeiture_offset_applied)
                        if row.forfeiture_offset_applied is not None
                        else None
                    ),
                    "Net employer cost": (
                        float(row.net_employer_cost)
                        if row.net_employer_cost is not None
                        else None
                    ),
                    "Gross % of comp": float(row.gross_cost_pct_of_compensation),
                    "Net % of comp": (
                        float(row.net_cost_pct_of_compensation)
                        if row.net_cost_pct_of_compensation is not None
                        else None
                    ),
                    "Offset basis": (
                        "measured"
                        if row.offset_basis_available
                        else neutralize_formula(
                            row.offset_unavailable_reason or "unavailable"
                        )
                    ),
                }
                for row in item.years
            ]
            rows.append(
                {
                    "Year": "Horizon total",
                    "Gross employer cost": float(item.total_gross_employer_cost),
                    "Forfeiture offset applied": float(item.total_forfeiture_offset),
                    "Net employer cost": float(item.total_net_employer_cost),
                }
            )
            pd.DataFrame(rows).to_excel(
                writer, sheet_name=_cost_sheet_name(item.scenario_name), index=False
            )

        # The artifact that sells a plan amendment: the same table with and
        # without the change, side by side.
        comparison = [
            {
                "Scenario": neutralize_formula(item.scenario_name),
                "Vesting schedule": neutralize_formula(item.schedule_name),
                "Forfeiture policy": neutralize_formula(item.forfeiture_policy.value),
                "Gross employer cost": float(item.total_gross_employer_cost),
                "Forfeiture offset": float(item.total_forfeiture_offset),
                "Net employer cost": float(item.total_net_employer_cost),
                "Years without offset basis": ", ".join(
                    str(year) for year in item.years_without_offset_basis
                ),
            }
            for item in series
        ]
        pd.DataFrame(comparison).to_excel(
            writer, sheet_name="Net_Cost_Comparison", index=False
        )

    return path


# Default command
@analyze_command.command(name="", hidden=True)
def default(
    target: str = typer.Argument(
        "workforce", help="Analysis target (workforce, events, scenario)"
    ),
    config: Optional[str] = typer.Option(None, "--config", "-c"),
    database: Optional[str] = typer.Option(None, "--database"),
    trend: bool = typer.Option(False, "--trend"),
    export: Optional[str] = typer.Option(None, "--export"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
):
    """Default analyze command - routes to workforce analysis."""
    if target == "workforce":
        analyze_workforce(
            config=config,
            database=database,
            trend=trend,
            export=export,
            verbose=verbose,
        )
    else:
        console.print(f"[yellow]Unknown analysis target: {target}[/yellow]")
        console.print("Available targets: workforce, events, scenario")
        raise typer.Exit(1)
