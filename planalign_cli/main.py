#!/usr/bin/env python3
"""
PlanAlign Engine CLI

Rich-based CLI wrapper for PlanAlign Engine with enhanced user experience.
Wraps existing planalign_orchestrator functionality with beautiful terminal interfaces.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from planalign_ensemble.models import METRIC_REGISTRY

from .commands.studio import launch_studio
from .commands.sync import (
    sync_init,
    sync_push,
    sync_pull,
    sync_status as sync_status_cmd,
    sync_log,
    sync_disconnect,
)

# Initialize Rich console
console = Console()

# Main app
app = typer.Typer(
    name="planalign",
    help="PlanAlign Engine CLI - Enterprise workforce simulation platform",
    rich_markup_mode="rich",
    no_args_is_help=True,
    add_completion=True,
)


# Add version callback
def version_callback(value: bool):
    if value:
        from planalign_cli import __version__

        console.print(f"PlanAlign Engine v{__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Optional[bool] = typer.Option(
        None,
        "--version",
        "-V",
        callback=version_callback,
        is_eager=True,
        help="Show version information",
    ),
):
    """
    [bold blue]PlanAlign Engine CLI[/bold blue]

    Enterprise-grade workforce simulation and event sourcing platform with
    beautiful terminal interfaces and enhanced user experience.

    [dim]Examples:[/dim]
        planalign status                    # Check system health
        planalign simulate 2025-2027        # Run multi-year simulation
        planalign batch --scenarios baseline # Run batch scenarios
    """
    pass


# Register commands directly instead of as command groups
from .commands.simulate import run_simulation  # noqa: E402
from .commands.status import show_status, health_check  # noqa: E402
from .commands.batch import run_batch  # noqa: E402
from .commands.validate import validate_config  # noqa: E402
from .commands.calibrate import run_calibration  # noqa: E402
from .commands.fit import run_fit  # noqa: E402
from .commands.backtest import run_backtest_command  # noqa: E402
from .commands.optimize import run_optimize  # noqa: E402
from .commands.provenance import generate_provenance_report  # noqa: E402
from .commands.gc import gc_command  # noqa: E402
from .commands.validate_change import run_validate_change  # noqa: E402
from .commands.census import census_app  # noqa: E402

# Fast compensation calibration (Feature 105) -- run_calibration already carries
# its full typer signature, so register it directly.
app.command("calibrate")(run_calibration)

# Evidence loop I (issue #458): fit parameters from census history. run_fit
# carries its full typer signature too.
app.command("fit")(run_fit)
app.command("backtest")(run_backtest_command)
app.command("optimize")(run_optimize)
# Disk reclaim for old Studio runs and var/ campaign artifacts (#660).
app.command("gc")(gc_command)


@app.command("evidence-pack")
def evidence_pack(
    scenario_path: Path = typer.Argument(
        ..., help="Scenario directory containing a managed or legacy result"
    ),
    metric: str = typer.Option(..., "--metric", help="Canonical evidence metric"),
    base_year: int = typer.Option(..., "--base-year", min=1900, max=2200),
    target_year: int = typer.Option(..., "--target-year", min=1900, max=2200),
    output: Optional[Path] = typer.Option(
        None, "--output", help="Write canonical Markdown to this path"
    ),
    force: bool = typer.Option(
        False, "--force", help="Replace an existing output file"
    ),
):
    """Generate a cited driver decomposition from an existing scenario result."""
    if metric not in METRIC_REGISTRY:
        choices = ", ".join(METRIC_REGISTRY)
        raise typer.BadParameter(
            f"metric must be one of: {choices}", param_hint="--metric"
        )
    from .commands.evidence_pack import generate_evidence_pack

    generate_evidence_pack(scenario_path, metric, base_year, target_year, output, force)


@app.command("provenance")
def provenance(
    run_id: str = typer.Argument(..., help="Exact archived run UUID"),
    output_dir: Path = typer.Option(
        ..., "--output-dir", help="Report destination directory"
    ),
    workspaces_root: Optional[Path] = typer.Option(
        None, "--workspaces-root", help="Studio workspace root"
    ),
    force: bool = typer.Option(
        False, "--force", help="Replace an existing report pair"
    ),
):
    """Generate a tamper-evident audit report without rerunning a simulation."""
    generate_provenance_report(run_id, output_dir, workspaces_root, force)


# Main simulate command - direct access
@app.command("simulate")
def simulate(
    years: str = typer.Argument(..., help="Year range (e.g., '2025-2027' or '2025')"),
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Path to simulation config YAML"
    ),
    database: Optional[str] = typer.Option(
        None, "--database", help="Path to DuckDB database file"
    ),
    dbt_project_dir: Optional[str] = typer.Option(
        None, "--dbt-project-dir", help="Path to an isolated dbt project directory"
    ),
    threads: Optional[int] = typer.Option(
        None, "--threads", help="Number of dbt threads"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be executed without running"
    ),
    fail_on_validation_error: bool = typer.Option(
        False, "--fail-on-validation-error", help="Fail simulation on validation errors"
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show detailed output"),
    growth: Optional[str] = typer.Option(
        None, "--growth", help="Target growth rate (e.g., '3.5%' or '0.035')"
    ),
    params: Optional[str] = typer.Option(
        None,
        "--params",
        help="Fitted parameter pack directory from `planalign fit`",
    ),
    seeds: Optional[int] = typer.Option(
        None, "--seeds", min=1, help="Run an isolated ensemble of N seeds"
    ),
    seed_list: Optional[str] = typer.Option(
        None, "--seed-list", help="Comma-separated explicit ensemble seeds"
    ),
    attribution: bool = typer.Option(
        False, "--attribution", help="Measure one-factor-at-a-time variance attribution"
    ),
    attribution_seeds: Optional[int] = typer.Option(
        None, "--attribution-seeds", min=1, help="Headline seed subset for attribution"
    ),
    attribution_anchors: Optional[int] = typer.Option(
        None,
        "--attribution-anchors",
        min=1,
        help="Anchor seeds A averaged per subsystem (default 5)",
    ),
    min_seeds: int = typer.Option(
        10, "--min-seeds", min=1, help="Minimum successful seeds for bands"
    ),
    discard_seed_dbs: bool = typer.Option(
        False,
        "--discard-seed-dbs",
        help="Discard per-seed databases after aggregate persistence",
    ),
    threshold: Optional[list[str]] = typer.Option(
        None,
        "--threshold",
        help="Repeatable ensemble threshold in metric:value form",
    ),
    parallel: Optional[int] = typer.Option(
        None,
        "--parallel",
        min=1,
        help="Ensemble seed worker processes (default: sized from CPU and memory)",
    ),
):
    """🎯 Run multi-year workforce simulation with Rich progress tracking."""
    run_simulation(
        years=years,
        config=config,
        database=database,
        dbt_project_dir=dbt_project_dir,
        threads=threads,
        dry_run=dry_run,
        fail_on_validation_error=fail_on_validation_error,
        verbose=verbose,
        growth=growth,
        params=params,
        seeds=seeds,
        seed_list=seed_list,
        attribution=attribution,
        attribution_seeds=attribution_seeds,
        attribution_anchors=attribution_anchors,
        min_seeds=min_seeds,
        discard_seed_dbs=discard_seed_dbs,
        threshold=threshold,
        parallel=parallel,
    )


@app.command("validate-change")
def validate_change(
    census: Optional[List[Path]] = typer.Option(
        None,
        "--census",
        help="Census parquet to validate at (repeatable). Omit to use the config's "
        "census. Pass a ~60k census to exercise the scale gate that catches "
        "scale-dependent bugs.",
    ),
    config: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="Base simulation config YAML (default: config/simulation_config.yaml)",
    ),
    years: str = typer.Option(
        "2025-2027", "--years", help="Simulation horizon, e.g. '2025-2029'"
    ),
    keep_dbs: bool = typer.Option(
        False,
        "--keep-dbs",
        help="Keep the isolated baseline/candidate DBs for inspection",
    ),
    workdir: Optional[Path] = typer.Option(
        None, "--workdir", help="Directory for the isolated DBs (default: a temp dir)"
    ),
    baseline_db: Optional[Path] = typer.Option(
        None, "--baseline-db", help="Frozen A+B baseline DuckDB"
    ),
    candidate_db: Optional[Path] = typer.Option(
        None, "--candidate-db", help="Isolated candidate DuckDB"
    ),
    characterization: Optional[Path] = typer.Option(
        None, "--characterization", help="Checked baseline characterization JSON"
    ),
    exclusions: Optional[Path] = typer.Option(
        None, "--exclusions", help="Exact relation-column exclusion YAML"
    ),
    phase: Optional[str] = typer.Option(
        None, "--phase", help="Feature 122 migration phase identifier"
    ),
    checkpoint: Optional[str] = typer.Option(
        None, "--checkpoint", help="Optional phase checkpoint identifier"
    ),
):
    """✅ Validate an uncommitted change is output-neutral (isolated-DB parity gate).

    Builds HEAD (baseline, your change stashed) and the working tree (candidate) into
    isolated DBs and compares mart parity, dbt invocation count, and peak RSS. Never
    touches the shared dev DB. Exits non-zero on any mismatch.
    """
    run_validate_change(
        census=census,
        config=config,
        years=years,
        keep_dbs=keep_dbs,
        workdir=workdir,
        baseline_db=baseline_db,
        candidate_db=candidate_db,
        characterization=characterization,
        exclusions=exclusions,
        phase=phase,
        checkpoint=checkpoint,
    )


# Status commands
@app.command("status")
def status(
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Path to simulation config YAML"
    ),
    database: Optional[str] = typer.Option(
        None, "--database", help="Path to DuckDB database file"
    ),
    detailed: bool = typer.Option(
        False, "--detailed", "-d", help="Show detailed system information"
    ),
):
    """🔍 Show comprehensive system status and health."""
    show_status(config=config, database=database, detailed=detailed)


@app.command("health")
def health(
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Path to simulation config YAML"
    ),
):
    """🏥 Quick health check for system readiness."""
    health_check(config=config)


# Batch command
@app.command("batch")
def batch(
    scenarios: Optional[list[str]] = typer.Option(
        None,
        "--scenarios",
        help="Specific scenario names to run (comma-separated or multiple flags)",
    ),
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Base configuration file"
    ),
    scenarios_dir: Optional[str] = typer.Option(
        None, "--scenarios-dir", help="Directory containing scenario YAML files"
    ),
    output_dir: Optional[str] = typer.Option(
        None, "--output-dir", help="Output directory for batch results"
    ),
    export_format: str = typer.Option(
        "excel", "--export-format", help="Export format (excel, csv)"
    ),
    threads: int = typer.Option(1, "--threads", help="Number of dbt threads"),
    optimization: str = typer.Option(
        "medium", "--optimization", help="Optimization level (low, medium, high)"
    ),
    clean: bool = typer.Option(
        False,
        "--clean",
        help="Delete DuckDB databases before running for a clean start",
    ),
    parallel: Optional[int] = typer.Option(
        None,
        "--parallel",
        "-p",
        min=1,
        help=(
            "Worker processes to run scenarios across. Default: sized from "
            "available memory (~1.5 GiB/worker) and CPU count. Use 1 to force "
            "serial execution."
        ),
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show detailed output"),
    seeds: Optional[int] = typer.Option(
        None, "--seeds", min=1, help="Run an isolated ensemble per scenario"
    ),
    seed_list: Optional[str] = typer.Option(
        None, "--seed-list", help="Comma-separated explicit ensemble seeds"
    ),
    attribution: bool = typer.Option(
        False, "--attribution", help="Measure one-factor-at-a-time variance attribution"
    ),
    attribution_seeds: Optional[int] = typer.Option(
        None, "--attribution-seeds", min=1, help="Headline seed subset for attribution"
    ),
    attribution_anchors: Optional[int] = typer.Option(
        None,
        "--attribution-anchors",
        min=1,
        help="Anchor seeds A averaged per subsystem (default 5)",
    ),
    min_seeds: int = typer.Option(10, "--min-seeds", min=1),
    discard_seed_dbs: bool = typer.Option(False, "--discard-seed-dbs"),
    threshold: Optional[list[str]] = typer.Option(
        None, "--threshold", help="Repeatable ensemble threshold in metric:value form"
    ),
):
    """📊 Run multiple scenarios with Excel export."""
    # Handle comma-separated scenario names for user convenience
    if scenarios and len(scenarios) == 1 and "," in scenarios[0]:
        scenarios = [s.strip() for s in scenarios[0].split(",")]

    run_batch(
        scenarios=scenarios,
        config=config,
        scenarios_dir=scenarios_dir,
        output_dir=output_dir,
        export_format=export_format,
        threads=threads,
        optimization=optimization,
        clean=clean,
        parallel=parallel,
        verbose=verbose,
        seeds=seeds,
        seed_list=seed_list,
        attribution=attribution,
        attribution_seeds=attribution_seeds,
        attribution_anchors=attribution_anchors,
        min_seeds=min_seeds,
        discard_seed_dbs=discard_seed_dbs,
        threshold=threshold,
    )


# Validate command
@app.command("validate")
def validate(
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Path to simulation config YAML"
    ),
    enforce_identifiers: bool = typer.Option(
        False, "--enforce-identifiers", help="Require scenario_id and plan_design_id"
    ),
):
    """✅ Validate simulation configuration."""
    validate_config(config=config, enforce_identifiers=enforce_identifiers)


# Analyze command
@app.command("analyze")
def analyze(
    target: str = typer.Argument(
        "workforce", help="Analysis target (workforce, events, scenario, cost)"
    ),
    config: Optional[str] = typer.Option(
        None, "--config", "-c", help="Path to simulation config YAML"
    ),
    database: Optional[str] = typer.Option(
        None,
        "--database",
        help=(
            "Path to DuckDB database file. For `analyze cost`, a comma-separated "
            "list compares several scenarios in one pass."
        ),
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
    scenario: Optional[str] = typer.Option(
        None, "--scenario", help="Scenario name for scenario analysis"
    ),
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace ID for scenario analysis"
    ),
    compare: Optional[str] = typer.Option(
        None, "--compare", help="Compare with another scenario"
    ),
    vesting_schedule: str = typer.Option(
        "graded_5_year",
        "--vesting-schedule",
        help="`analyze cost`: vesting schedule to project forfeitures under",
    ),
    forfeiture_policy: str = typer.Option(
        "offset_employer_contributions",
        "--forfeiture-policy",
        help=(
            "`analyze cost`: offset_employer_contributions | pay_plan_expenses | "
            "reallocate_to_participants (the last applies no employer offset)"
        ),
    ),
    require_hours_credit: bool = typer.Option(
        False,
        "--require-hours-credit",
        help="`analyze cost`: require the hours threshold for vesting credit",
    ),
    hours_threshold: int = typer.Option(
        1000,
        "--hours-threshold",
        help="`analyze cost`: minimum annual hours for vesting credit",
    ),
    output: Optional[str] = typer.Option(
        None, "--output", "-o", help="`analyze cost`: output path for --export excel"
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show detailed output"),
):
    """📊 Analyze simulation results with Rich tables and terminal-based visualizations."""
    from .commands.analyze import (
        analyze_cost,
        analyze_workforce,
        analyze_events,
        analyze_scenario,
    )

    if target == "workforce":
        analyze_workforce(
            config=config,
            database=database,
            start_year=start_year,
            end_year=end_year,
            trend=trend,
            export=export,
            verbose=verbose,
        )
    elif target == "events":
        analyze_events(
            config=config,
            database=database,
            year=None,  # Not supported in main analyze command
            event_type=None,  # Not supported in main analyze command
            verbose=verbose,
        )
    elif target == "scenario":
        if not scenario:
            console.print("[yellow]Scenario analysis requires a scenario name[/yellow]")
            console.print(
                "Usage: planalign analyze scenario --scenario <scenario_name>"
            )
            raise typer.Exit(1)
        analyze_scenario(
            scenario_name=scenario,
            workspace=workspace,
            config=config,
            compare=compare,
            export=export,
            verbose=verbose,
        )
    elif target == "cost":
        # #444: gross / forfeiture offset / net employer cost, from the same
        # shared function Studio's Cost Comparison page and the export use.
        databases = [
            item.strip() for item in (database or "").split(",") if item.strip()
        ]
        analyze_cost(
            database=databases,
            vesting_schedule=vesting_schedule,
            forfeiture_policy=forfeiture_policy,
            require_hours_credit=require_hours_credit,
            hours_threshold=hours_threshold,
            export=export,
            output=output,
            verbose=verbose,
        )
    else:
        console.print(f"[yellow]Unknown analysis target: {target}[/yellow]")
        console.print("Available targets: workforce, events, scenario, cost")
        raise typer.Exit(1)


@app.command("report")
def report(
    scenario: str = typer.Argument(
        ..., help="Scenario ID, or a batch directory identifier"
    ),
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace ID"
    ),
    compare: Optional[str] = typer.Option(
        None, "--compare", help="Comma-separated scenario IDs"
    ),
    anchor: Optional[str] = typer.Option(
        None,
        "--anchor",
        help="Scenario (ID or name) differences are measured against; "
        "defaults to SCENARIO",
    ),
    format: str = typer.Option(
        "pdf", "--format", help="Report format: pdf, pptx, or html"
    ),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Output path"),
    template_dir: Optional[str] = typer.Option(
        None, "--template-dir", help="Override report template directory"
    ),
):
    """Render a plan-design comparison report from existing analytics."""
    from planalign_api.config import get_settings
    from planalign_api.services.report_service import (
        ReportNotFoundError,
        ReportRequestError,
        ReportTemplateError,
        build_scenario_report,
        render_report,
    )
    from planalign_api.storage.workspace_storage import WorkspaceStorage

    if format not in {"pdf", "pptx", "html"}:
        raise typer.BadParameter("format must be pdf, pptx, or html")
    if not workspace:
        raise typer.BadParameter(
            "--workspace is required for a workspace scenario report"
        )
    try:
        report_model = build_scenario_report(
            WorkspaceStorage(get_settings().workspaces_root),
            workspace,
            scenario,
            (
                [item.strip() for item in compare.split(",") if item.strip()]
                if compare
                else None
            ),
            anchor=anchor,
        )
    except ReportRequestError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except ReportNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    target = Path(output or f"{scenario}-report.{format}")
    try:
        render_report(
            report_model, target, format, Path(template_dir) if template_dir else None
        )
    except ReportTemplateError as exc:
        raise typer.BadParameter(str(exc), param_hint="'--template-dir'") from exc
    console.print(f"Report written to {target}")


# Studio command - launch API + Frontend
@app.command("studio")
def studio(
    api_port: int = typer.Option(8000, "--api-port", help="Port for the API backend"),
    frontend_port: int = typer.Option(
        5173, "--frontend-port", help="Port for the frontend dev server"
    ),
    host: Optional[str] = typer.Option(
        None,
        "--host",
        help=(
            "Bind host override. Defaults to PLANALIGN_API_HOST or 127.0.0.1; "
            "use 'auto' to detect the LAN IP."
        ),
    ),
    api_only: bool = typer.Option(
        False, "--api-only", help="Only start the API backend"
    ),
    frontend_only: bool = typer.Option(
        False, "--frontend-only", help="Only start the frontend"
    ),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Don't open browser automatically"
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Show detailed output from servers"
    ),
    production: bool = typer.Option(
        False,
        "--production",
        help=(
            "Serve the built Studio from the API process, without auto-reload "
            "or the Vite dev server. Build first: cd planalign_studio && "
            "npm ci && npm run build."
        ),
    ),
):
    """🚀 Launch PlanAlign Studio (API + Frontend)."""
    launch_studio(
        api_port=api_port,
        frontend_port=frontend_port,
        host=host,
        api_only=api_only,
        frontend_only=frontend_only,
        no_browser=no_browser,
        verbose=verbose,
        production=production,
    )


# Sync commands - workspace cloud synchronization (E083)
sync_app = typer.Typer(
    name="sync",
    help="Workspace cloud synchronization (Git-based)",
    no_args_is_help=True,
)


@sync_app.command("init")
def sync_init_cmd(
    remote_url: str = typer.Argument(
        ..., help="Git remote URL (e.g., git@github.com:user/planalign-workspaces.git)"
    ),
    branch: str = typer.Option("main", "--branch", "-b", help="Branch to use for sync"),
    auto_sync: bool = typer.Option(
        False, "--auto-sync", help="Enable automatic sync on changes"
    ),
):
    """Initialize workspace sync with a Git remote."""
    sync_init(remote_url=remote_url, branch=branch, auto_sync=auto_sync)


@sync_app.command("push")
def sync_push_cmd(
    message: Optional[str] = typer.Option(
        None, "--message", "-m", help="Custom commit message"
    ),
):
    """Push local workspace changes to remote."""
    sync_push(message=message)


@sync_app.command("pull")
def sync_pull_cmd():
    """Pull remote changes to local workspaces."""
    sync_pull()


@sync_app.command("status")
def sync_status_command():
    """Show current sync status."""
    sync_status_cmd()


@sync_app.command("log")
def sync_log_cmd(
    limit: int = typer.Option(
        20, "--limit", "-n", help="Number of log entries to show"
    ),
):
    """Show sync operation history."""
    sync_log(limit=limit)


@sync_app.command("disconnect")
def sync_disconnect_cmd():
    """Disconnect sync from remote."""
    sync_disconnect()


# Add sync subcommand to main app
app.add_typer(sync_app, name="sync")
app.add_typer(census_app, name="census")


def cli_main():
    """Entry point for the CLI."""
    from planalign_core.process_security import restrict_file_permissions

    restrict_file_permissions()
    try:
        app()
    except KeyboardInterrupt:
        console.print("\n🛑 [yellow]Operation cancelled by user[/yellow]")
        sys.exit(130)
    except Exception as e:
        console.print(f"\n❌ [bold red]Error:[/bold red] {e}")
        sys.exit(1)


if __name__ == "__main__":
    cli_main()
