#!/usr/bin/env python3
"""
Excel Export Module for E069: Streamlined Scenario Batch Processing

Export simulation results to analyst-friendly Excel workbooks with metadata and splitting options.

Features:
- Multi-year workforce snapshot export with optional per-year sheet splitting
- Summary metrics sheet with key workforce KPIs
- Event counts sheet with hire/termination/promotion trends
- Metadata sheet with scenario config, git SHA, pipeline version, random seed
- Professional formatting with auto-sized columns
- CSV fallback support
- Comparison workbook generation across scenarios
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import pandas as pd
from pandas.io.formats.excel import ExcelFormatter
from xlsxwriter.format import Format
from xlsxwriter.worksheet import Worksheet

from planalign_core.constants import (
    COL_EMPLOYEE_ID,
    COL_EVENT_TYPE,
    COL_SIMULATION_YEAR,
    TABLE_FCT_WORKFORCE_SNAPSHOT,
    TABLE_FCT_YEARLY_EVENTS,
)
from planalign_core.duckdb_access import ConfigValue, open_result_database
from planalign_core.process_security import scrub_child_env
from planalign_core.spreadsheet_safety import neutralize_formula
from .utils import DatabaseConnectionManager

logger = logging.getLogger(__name__)

# Regex for validating SQL identifiers (table names) that can't be parameterized
_VALID_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_]\w*$")

# Characters that are invalid in filenames on Windows/macOS/Linux, plus control chars
_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Auto-size column widths from a sample of rows rather than the full sheet.
# Scanning every cell of a 600K-row Events_Detail sheet cell-by-cell in pure
# Python (openpyxl has no C-accelerated path) turns export into a multi-minute
# stall; a few hundred rows is enough to estimate a representative width.
_AUTOSIZE_SAMPLE_ROWS = 200


def _safe_filename_component(
    name: str, *, fallback: str = "scenario", max_length: int = 100
) -> str:
    """Sanitize an arbitrary string for safe use as a filename component.

    Analysts can name scenarios with characters that are illegal in filenames
    (e.g. ``/``, ``:``, ``*``, ``?``), which previously caused the Excel/CSV
    export to fail when it built ``{scenario_name}_results.xlsx``. This replaces
    those characters (and control characters) with underscores, trims the
    leading/trailing whitespace and dots that Windows rejects, caps the length,
    and falls back to a default when nothing usable remains.
    """
    if name is None:
        return fallback
    sanitized = _UNSAFE_FILENAME_CHARS_RE.sub("_", str(name))
    sanitized = sanitized.strip().strip(". ").strip()
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length].rstrip(". ")
    return sanitized or fallback


class ExcelExporter:
    """Export simulation results to analyst-friendly Excel workbooks with metadata and splitting options."""

    def __init__(
        self, db_manager: DatabaseConnectionManager, *, split_threshold: int = 750_000
    ):
        """Initialize Excel exporter with database connection manager.

        Args:
            db_manager: Database connection manager for accessing simulation data
            split_threshold: Row threshold for splitting workforce snapshot into per-year sheets
        """
        self.db_manager = db_manager
        self.split_threshold = split_threshold

    def export_scenario_results(
        self,
        *,
        scenario_name: str,
        output_dir: Path,
        config: Any,
        seed: int,
        export_format: str = "excel",
        split_by_year: Optional[bool] = None,
        ensemble_db_path: Optional[Path] = None,
    ) -> Path:
        """Export complete scenario results to Excel workbook or CSV files.

        Args:
            scenario_name: Name of the scenario being exported
            output_dir: Output directory for exported files
            config: SimulationConfig object with scenario parameters
            seed: Random seed used for the simulation
            export_format: Export format ('excel' or 'csv')
            split_by_year: Force splitting by year (auto-determined if None)
            ensemble_db_path: Optional dedicated ensemble aggregate database.

        Returns:
            Path to the main export file or directory
        """
        # Sanitize the scenario name before it is used to build output filenames;
        # analysts may include characters that are illegal on the filesystem.
        scenario_name = _safe_filename_component(scenario_name)

        output_dir.mkdir(parents=True, exist_ok=True)

        # ``--discard-seed-dbs`` intentionally leaves the aggregate database as
        # the only ensemble artifact. Do not open the missing primary path in
        # that case: DuckDB would create an empty file merely to discover that
        # there is no workforce mart to export.
        if (
            ensemble_db_path is not None
            and export_format.lower() == "excel"
            and not self.db_manager.db_path.exists()
        ):
            return self._create_ensemble_only_export(
                scenario_name, output_dir, ensemble_db_path
            )

        with self.db_manager.get_connection() as conn:
            # Check if workforce snapshot table exists
            table_exists = self._check_table_exists(conn, TABLE_FCT_WORKFORCE_SNAPSHOT)
            if not table_exists:
                if ensemble_db_path is not None and export_format.lower() == "excel":
                    return self._create_ensemble_only_export(
                        scenario_name, output_dir, ensemble_db_path
                    )
                logger.warning(
                    "fct_workforce_snapshot table not found, creating minimal export"
                )
                return self._create_minimal_export(
                    scenario_name, output_dir, export_format
                )

            # Determine total rows and whether to split by year
            total_rows = self._query_to_df(
                conn,
                f"SELECT COUNT(*) AS cnt FROM {TABLE_FCT_WORKFORCE_SNAPSHOT}",
            )["cnt"].iloc[0]
            split = (
                split_by_year
                if split_by_year is not None
                else total_rows > self.split_threshold
            )

            if export_format.lower() == "csv":
                return self._export_csv(
                    scenario_name, output_dir, conn, config, seed, split
                )
            else:
                return self._export_excel(
                    scenario_name,
                    output_dir,
                    conn,
                    config,
                    seed,
                    split,
                    total_rows,
                    ensemble_db_path=ensemble_db_path,
                )

    def _check_table_exists(self, conn, table_name: str) -> bool:
        """Check if a table exists in the database.

        Args:
            conn: Database connection
            table_name: Name of the table to check

        Returns:
            True if table exists, False otherwise
        """
        try:
            result = conn.execute(
                "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?",
                [table_name],
            ).fetchone()
            return result[0] > 0 if result else False
        except Exception:
            # Try direct query as fallback — validate identifier since it can't be parameterized
            try:
                if not _VALID_IDENTIFIER_RE.match(table_name):
                    return False
                conn.execute(f"SELECT COUNT(*) FROM {table_name} LIMIT 1").fetchone()
                return True
            except Exception:
                return False

    def _query_to_df(
        self,
        conn,
        query: str,
        params: Optional[Sequence[Any]] = None,
    ) -> pd.DataFrame:
        """Execute a SQL query using DuckDB and return the results as a DataFrame.

        Args:
            conn: DuckDB connection
            query: SQL query to execute
            params: Optional parameters for the query

        Returns:
            pandas DataFrame with query results
        """
        if params is None:
            return conn.execute(query).df()
        return conn.execute(query, params).df()

    def _create_minimal_export(
        self, scenario_name: str, output_dir: Path, export_format: str
    ) -> Path:
        """Create minimal export when main tables are not available.

        Args:
            scenario_name: Name of the scenario
            output_dir: Output directory
            export_format: Export format

        Returns:
            Path to the minimal export file
        """
        if export_format.lower() == "csv":
            minimal_path = output_dir / f"{scenario_name}_minimal_export.csv"
            self._write_csv(
                pd.DataFrame(
                    {"message": ["Simulation completed but no data tables found"]}
                ),
                minimal_path,
            )
            return minimal_path
        else:
            minimal_path = output_dir / f"{scenario_name}_minimal_export.xlsx"
            with pd.ExcelWriter(minimal_path, engine="openpyxl") as writer:
                pd.DataFrame(
                    {"message": ["Simulation completed but no data tables found"]}
                ).to_excel(writer, sheet_name="Status", index=False)
                self._mark_text_cells(writer.sheets["Status"])
            return minimal_path

    @staticmethod
    def _neutralize_csv_frame(df: pd.DataFrame) -> pd.DataFrame:
        """Neutralize formula-leading string values before writing CSV.

        Only Python ``str`` values are prefixed; numeric values (including
        negative numbers) and missing values are left untouched.
        """
        out = df.copy()
        out.columns = [
            neutralize_formula(col) if isinstance(col, str) else col
            for col in out.columns
        ]
        for col in out.columns:
            ser = out[col]
            if isinstance(ser.dtype, pd.CategoricalDtype):
                out[col] = ser.astype(object).map(
                    lambda v: neutralize_formula(v) if isinstance(v, str) else v
                )
            elif ser.dtype == object or pd.api.types.is_string_dtype(ser):
                out[col] = ser.map(
                    lambda v: neutralize_formula(v) if isinstance(v, str) else v
                )
        return out

    @classmethod
    def _write_csv(cls, df: pd.DataFrame, path: Path) -> None:
        """Write a DataFrame to CSV with formula-trigger strings neutralized."""
        cls._neutralize_csv_frame(df).to_csv(path, index=False)

    @staticmethod
    def _mark_text_cells(worksheet: Any) -> None:
        """Ensure openpyxl stores every string cell as plain text, never a formula."""
        for row in worksheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.data_type == "f":
                    cell.data_type = "s"

    def _export_csv(
        self,
        scenario_name: str,
        output_dir: Path,
        conn,
        config: Any,
        seed: int,
        split: bool,
    ) -> Path:
        """Export scenario results to CSV files.

        Args:
            scenario_name: Name of the scenario
            output_dir: Output directory
            conn: Database connection
            config: SimulationConfig object
            seed: Random seed
            split: Whether to split workforce snapshot by year

        Returns:
            Path to the output directory containing CSV files
        """
        # Export workforce snapshot
        if split:
            # Export per-year CSV files
            years = self._query_to_df(
                conn,
                f"SELECT DISTINCT {COL_SIMULATION_YEAR} FROM {TABLE_FCT_WORKFORCE_SNAPSHOT} ORDER BY {COL_SIMULATION_YEAR}",
            )[COL_SIMULATION_YEAR].tolist()

            for year in years:
                df_year = self._query_to_df(
                    conn,
                    f"SELECT * FROM {TABLE_FCT_WORKFORCE_SNAPSHOT} WHERE {COL_SIMULATION_YEAR} = ? ORDER BY {COL_EMPLOYEE_ID}",
                    params=[year],
                )
                self._write_csv(
                    df_year, output_dir / f"{scenario_name}_workforce_{year}.csv"
                )
        else:
            # Single workforce snapshot CSV
            df_workforce = self._query_to_df(
                conn,
                f"SELECT * FROM {TABLE_FCT_WORKFORCE_SNAPSHOT} ORDER BY {COL_SIMULATION_YEAR}, {COL_EMPLOYEE_ID}",
            )
            self._write_csv(
                df_workforce, output_dir / f"{scenario_name}_workforce_snapshot.csv"
            )

        # Export summary metrics
        df_summary = self._calculate_summary_metrics(conn)
        self._write_csv(df_summary, output_dir / f"{scenario_name}_summary_metrics.csv")

        # Export events if table exists
        if self._check_table_exists(conn, TABLE_FCT_YEARLY_EVENTS):
            # Full event-level detail
            df_events_detail = self._query_to_df(
                conn,
                f"SELECT * FROM {TABLE_FCT_YEARLY_EVENTS} ORDER BY {COL_SIMULATION_YEAR}, {COL_EMPLOYEE_ID}, {COL_EVENT_TYPE}",
            )
            self._write_csv(
                df_events_detail, output_dir / f"{scenario_name}_events_detail.csv"
            )

            # Aggregated summary
            df_events = self._calculate_events_summary(conn)
            self._write_csv(
                df_events, output_dir / f"{scenario_name}_events_summary.csv"
            )

        # Export metadata
        df_metadata = self._build_metadata_dataframe(config, seed, conn, split=split)
        self._write_csv(df_metadata, output_dir / f"{scenario_name}_metadata.csv")

        return output_dir

    def _export_excel(
        self,
        scenario_name: str,
        output_dir: Path,
        conn,
        config: Any,
        seed: int,
        split: bool,
        total_rows: int,
        *,
        ensemble_db_path: Optional[Path] = None,
    ) -> Path:
        """Export scenario results to Excel workbook.

        Args:
            scenario_name: Name of the scenario
            output_dir: Output directory
            conn: Database connection
            config: SimulationConfig object
            seed: Random seed
            split: Whether to split workforce snapshot by year
            total_rows: Total number of rows in workforce snapshot

        Returns:
            Path to the Excel workbook
        """
        excel_path = output_dir / f"{scenario_name}_results.xlsx"

        with pd.ExcelWriter(
            excel_path,
            engine="xlsxwriter",
            engine_kwargs={
                "options": {
                    "strings_to_urls": False,
                    "strings_to_formulas": False,
                    "strings_to_numbers": False,
                }
            },
        ) as writer:
            # Workforce Snapshot (single sheet or per-year)
            self._write_workforce_sheets(writer, conn, split)

            # Summary Metrics by Year
            df_summary = self._calculate_summary_metrics(conn)
            df_summary = self._sanitize_for_excel(df_summary)
            self._write_formatted_sheet(writer, "Summary_Metrics", df_summary)

            # Events Detail and Summary (if events table exists)
            if self._check_table_exists(conn, TABLE_FCT_YEARLY_EVENTS):
                # Full event-level detail for auditing
                self._write_events_detail_sheets(writer, conn)

                # Aggregated summary
                df_events = self._calculate_events_summary(conn)
                df_events = self._sanitize_for_excel(df_events)
                self._write_formatted_sheet(writer, "Events_Summary", df_events)

            # Metadata sheet
            df_metadata = self._build_metadata_dataframe(
                config, seed, conn, total_rows, split
            )
            df_metadata = self._sanitize_for_excel(df_metadata)
            self._write_formatted_sheet(writer, "Metadata", df_metadata)

            self._write_ensemble_sheets(writer, ensemble_db_path)

        return excel_path

    def _create_ensemble_only_export(
        self, scenario_name: str, output_dir: Path, ensemble_db_path: Path
    ) -> Path:
        """Export a valid aggregate-only workbook when no single-run mart exists."""
        excel_path = output_dir / f"{scenario_name}_results.xlsx"
        distributions = self._read_ensemble_distributions(ensemble_db_path)
        with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
            if distributions is None:
                pd.DataFrame(
                    {"message": ["Simulation completed but no data tables found"]}
                ).to_excel(writer, sheet_name="Status", index=False)
                self._mark_text_cells(writer.sheets["Status"])
                self._format_worksheet(writer.book["Status"])
            else:
                distributions = self._sanitize_for_excel(distributions)
                self._write_formatted_sheet(
                    writer, "Metric_Distributions", distributions
                )
            self._write_attribution_sheet(writer, ensemble_db_path)
        return excel_path

    def _write_ensemble_sheets(self, writer, ensemble_db_path: Optional[Path]) -> None:
        """Add the completed ensemble's distribution and attribution sheets."""
        distributions = self._read_ensemble_distributions(ensemble_db_path)
        if distributions is not None:
            distributions = self._sanitize_for_excel(distributions)
            self._write_formatted_sheet(writer, "Metric_Distributions", distributions)
        self._write_attribution_sheet(writer, ensemble_db_path)

    def _write_attribution_sheet(
        self, writer, ensemble_db_path: Optional[Path]
    ) -> None:
        """Add the anchor-averaged variance-share sheet when attribution ran.

        Re-enabled per #543: the estimator now averages conditional variance
        over several anchors (approximating each subsystem's first-order Sobol
        index) with a paired-bootstrap CI, rather than reporting one arbitrary
        anchor. It is still a main-effect-only share, not a full variance
        decomposition — the sheet's own columns (ci_low/ci_high, n_anchors)
        carry that context into the workbook.
        """
        attribution = self._read_ensemble_attribution(ensemble_db_path)
        if attribution is not None and not attribution.empty:
            attribution = self._sanitize_for_excel(attribution)
            self._write_formatted_sheet(writer, "Variance_Attribution", attribution)

    def _read_extra_config(self) -> Optional[Dict[str, ConfigValue]]:
        """Match a read-only pool's settings: DuckDB refuses a second connection
        to the same file (the batch ensemble workbook) with different ones."""
        if isinstance(self.db_manager, DatabaseConnectionManager):
            return self.db_manager.read_only_extra_config
        return None

    def _read_ensemble_distributions(
        self, ensemble_db_path: Optional[Path]
    ) -> Optional[pd.DataFrame]:
        """Read aggregate values through a short-lived read-only connection."""
        if ensemble_db_path is None or not ensemble_db_path.exists():
            return None
        with open_result_database(
            ensemble_db_path, extra_config=self._read_extra_config()
        ) as conn:
            present = conn.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'main' AND table_name = ? LIMIT 1",
                ["fct_metric_distributions"],
            ).fetchone()
            if present is None:
                return None
            return conn.execute(
                "SELECT metric, simulation_year, p10, p25, p50, p75, p90, "
                "mean, stddev, n_seeds, n_seeds_requested, is_sufficient, "
                "percentile_method FROM fct_metric_distributions "
                "ORDER BY metric, simulation_year"
            ).df()

    def _read_ensemble_attribution(
        self, ensemble_db_path: Optional[Path]
    ) -> Optional[pd.DataFrame]:
        """Read attribution evidence when the ensemble completed that opt-in step."""
        if ensemble_db_path is None or not ensemble_db_path.exists():
            return None
        with open_result_database(
            ensemble_db_path, extra_config=self._read_extra_config()
        ) as conn:
            present = conn.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'main' AND table_name = ? LIMIT 1",
                ["fct_variance_attribution"],
            ).fetchone()
            if present is None:
                return None
            return conn.execute(
                "SELECT subsystem, metric, simulation_year, variance_share, "
                "ci_low, ci_high, baseline_variance, frozen_variance, "
                "anchor_seeds, n_anchors, n_seeds, bootstrap_iterations, "
                "baselines_reused, baselines_executed, stochastic_status "
                "FROM fct_variance_attribution "
                "ORDER BY metric, simulation_year, stochastic_status, "
                "variance_share DESC NULLS LAST, subsystem"
            ).df()

    def _write_workforce_sheets(self, writer, conn, split: bool) -> None:
        """Write workforce snapshot data to Excel sheets.

        Args:
            writer: Excel writer object
            conn: Database connection
            split: Whether to split by year
        """
        if split:
            # Create per-year sheets
            years = self._query_to_df(
                conn,
                f"SELECT DISTINCT {COL_SIMULATION_YEAR} FROM {TABLE_FCT_WORKFORCE_SNAPSHOT} ORDER BY {COL_SIMULATION_YEAR}",
            )[COL_SIMULATION_YEAR].tolist()

            for year in years:
                df_year = self._query_to_df(
                    conn,
                    f"SELECT * FROM {TABLE_FCT_WORKFORCE_SNAPSHOT} WHERE {COL_SIMULATION_YEAR} = ? ORDER BY {COL_EMPLOYEE_ID}",
                    params=[year],
                )
                sheet_name = f"Workforce_{year}"
                df_year = self._sanitize_for_excel(df_year)
                self._write_formatted_sheet(writer, sheet_name, df_year)
        else:
            # Single workforce snapshot sheet
            df_workforce = self._query_to_df(
                conn,
                f"SELECT * FROM {TABLE_FCT_WORKFORCE_SNAPSHOT} ORDER BY {COL_SIMULATION_YEAR}, {COL_EMPLOYEE_ID}",
            )
            df_workforce = self._sanitize_for_excel(df_workforce)
            self._write_formatted_sheet(writer, "Workforce_Snapshot", df_workforce)

    def _write_events_detail_sheets(self, writer, conn) -> None:
        """Write event-level detail from fct_yearly_events to Excel sheets.

        Args:
            writer: Excel writer object
            conn: Database connection
        """
        df_events = self._query_to_df(
            conn,
            f"SELECT * FROM {TABLE_FCT_YEARLY_EVENTS} ORDER BY {COL_SIMULATION_YEAR}, {COL_EMPLOYEE_ID}, {COL_EVENT_TYPE}",
        )
        df_events = self._sanitize_for_excel(df_events)
        self._write_formatted_sheet(writer, "Events_Detail", df_events)

    def _sanitize_for_excel(self, df: pd.DataFrame) -> pd.DataFrame:
        """Ensure DataFrame is compatible with Excel writer.

        - Remove timezone info from datetime columns (convert to UTC then drop tz)
        - Leave other dtypes unchanged

        Args:
            df: Input DataFrame

        Returns:
            A copy of df safe to write to Excel
        """
        out = df.copy()
        for col in out.columns:
            ser = out[col]
            # Datetime dtypes (including tz-aware)
            if pd.api.types.is_datetime64_any_dtype(ser):
                tz = getattr(ser.dtype, "tz", None)
                if tz is not None:
                    # Convert to UTC for consistency, then drop timezone
                    out[col] = ser.dt.tz_convert("UTC").dt.tz_localize(None)
            # Object columns may contain Timestamp objects with tz
            elif ser.dtype == object:
                try:
                    if ser.apply(
                        lambda x: isinstance(x, pd.Timestamp) and x.tz is not None
                    ).any():
                        out[col] = ser.apply(
                            lambda x: (
                                x.tz_convert("UTC").tz_localize(None)
                                if isinstance(x, pd.Timestamp) and x.tz is not None
                                else x
                            )
                        )
                except Exception:
                    # If inspection fails, leave column as-is
                    pass
        return out

    def _calculate_summary_metrics(self, conn) -> pd.DataFrame:
        """Calculate summary metrics by simulation year.

        Args:
            conn: Database connection

        Returns:
            DataFrame with summary metrics by year
        """
        # Introspect available columns to avoid binder errors across schema variants
        cols = self._get_table_columns(conn, TABLE_FCT_WORKFORCE_SNAPSHOT)

        status_expr = None
        if "employment_status" in cols:
            status_expr = "COUNT(CASE WHEN employment_status = 'active' THEN 1 END) AS active_employees"
        elif "status" in cols:
            status_expr = (
                "COUNT(CASE WHEN status = 'active' THEN 1 END) AS active_employees"
            )
        else:
            status_expr = "CAST(NULL AS BIGINT) AS active_employees"

        enrolled_expr = (
            "COUNT(CASE WHEN enrollment_date IS NOT NULL THEN 1 END) AS enrolled_employees"
            if "enrollment_date" in cols
            else "CAST(NULL AS BIGINT) AS enrolled_employees"
        )

        salary_col_fallback = "salary" if "salary" in cols else None
        salary_col = (
            "current_salary" if "current_salary" in cols else salary_col_fallback
        )
        avg_salary_expr = (
            f"ROUND(AVG({salary_col}), 2) AS avg_salary"
            if salary_col
            else "CAST(NULL AS DOUBLE) AS avg_salary"
        )

        ee_contrib_expr = (
            "ROUND(SUM(COALESCE(employee_contribution_annual, 0)), 2) AS total_employee_contributions"
            if "employee_contribution_annual" in cols
            else "CAST(NULL AS DOUBLE) AS total_employee_contributions"
        )

        er_match_expr = (
            "ROUND(SUM(COALESCE(employer_match_annual, 0)), 2) AS total_employer_match"
            if "employer_match_annual" in cols
            else "CAST(NULL AS DOUBLE) AS total_employer_match"
        )

        deferral_col = None
        if "employee_deferral_rate" in cols:
            deferral_col = "employee_deferral_rate"
        elif "deferral_rate" in cols:
            deferral_col = "deferral_rate"
        avg_deferral_expr = (
            f"ROUND(AVG(COALESCE({deferral_col}, 0)), 4) AS avg_deferral_rate"
            if deferral_col
            else "CAST(NULL AS DOUBLE) AS avg_deferral_rate"
        )

        query = f"""
            SELECT
                {COL_SIMULATION_YEAR},
                COUNT(*) AS total_employees,
                {status_expr},
                {enrolled_expr},
                {avg_salary_expr},
                {ee_contrib_expr},
                {er_match_expr},
                {avg_deferral_expr}
            FROM {TABLE_FCT_WORKFORCE_SNAPSHOT}
            GROUP BY {COL_SIMULATION_YEAR}
            ORDER BY {COL_SIMULATION_YEAR}
        """

        return self._query_to_df(conn, query)

    def _calculate_events_summary(self, conn) -> pd.DataFrame:
        """Calculate events summary by simulation year and event type.

        Args:
            conn: Database connection

        Returns:
            DataFrame with event counts and metrics
        """
        return self._query_to_df(
            conn,
            f"""
            SELECT
                {COL_SIMULATION_YEAR},
                {COL_EVENT_TYPE},
                COUNT(*) AS event_count,
                ROUND(AVG(CASE
                    WHEN {COL_EVENT_TYPE} = 'raise' AND compensation_amount IS NOT NULL
                    THEN compensation_amount
                    END), 2) AS avg_new_salary_on_raise
            FROM {TABLE_FCT_YEARLY_EVENTS}
            GROUP BY {COL_SIMULATION_YEAR}, {COL_EVENT_TYPE}
            ORDER BY {COL_SIMULATION_YEAR}, {COL_EVENT_TYPE}
            """,
        )

    def _build_metadata_dataframe(
        self,
        config: Any,
        seed: int,
        conn,
        total_rows: Optional[int] = None,
        split: bool = False,
    ) -> pd.DataFrame:
        """Build metadata dataframe with scenario information.

        Args:
            config: SimulationConfig object
            seed: Random seed used
            conn: Database connection
            total_rows: Total rows in workforce snapshot (optional)
            split: Whether snapshot was split by year

        Returns:
            DataFrame with metadata information
        """
        # Get git metadata
        git_metadata = self._get_git_metadata()

        # Get simulation year range
        try:
            years = self._query_to_df(
                conn,
                f"SELECT MIN({COL_SIMULATION_YEAR}) AS min_y, MAX({COL_SIMULATION_YEAR}) AS max_y FROM {TABLE_FCT_WORKFORCE_SNAPSHOT}",
            ).iloc[0]
            start_year = (
                int(years["min_y"])
                if not pd.isna(years["min_y"])
                else config.simulation.start_year
            )
            end_year = (
                int(years["max_y"])
                if not pd.isna(years["max_y"])
                else config.simulation.end_year
            )
        except Exception:
            start_year = config.simulation.start_year
            end_year = config.simulation.end_year

        # Get total rows if not provided
        if total_rows is None:
            try:
                total_rows = self._query_to_df(
                    conn,
                    f"SELECT COUNT(*) AS cnt FROM {TABLE_FCT_WORKFORCE_SNAPSHOT}",
                )["cnt"].iloc[0]
            except Exception:
                total_rows = 0

        # Convert config to JSON-serializable dictionary
        try:
            config_dict = config.model_dump() if hasattr(config, "model_dump") else {}
        except Exception:
            config_dict = {}

        metadata_record = {
            "export_timestamp": pd.Timestamp.now().isoformat(),
            "git_sha": git_metadata.get("git_sha", "unknown"),
            "git_branch": git_metadata.get("git_branch", "unknown"),
            "git_clean": git_metadata.get("git_clean", False),
            "random_seed": seed,
            "start_year": start_year,
            "end_year": end_year,
            "workforce_rows": int(total_rows),
            "snapshot_split_by_year": bool(split),
            "target_growth_rate": config.simulation.target_growth_rate,
            "cola_rate": config.compensation.cola_rate,
            "merit_budget": config.compensation.merit_budget,
            "config_json": json.dumps(config_dict, default=str, indent=2),
        }

        # Convert to single-row DataFrame with transposed layout for readability
        metadata_items = []
        for key, value in metadata_record.items():
            if key == "config_json":
                # Split config JSON into multiple rows for readability
                try:
                    config_lines = str(value).split("\n")
                    for i, line in enumerate(config_lines):
                        metadata_items.append(
                            {"Parameter": f"config_json_line_{i+1:03d}", "Value": line}
                        )
                except Exception:
                    metadata_items.append({"Parameter": key, "Value": str(value)})
            else:
                metadata_items.append({"Parameter": key, "Value": str(value)})

        return pd.DataFrame(metadata_items)

    def _get_git_metadata(self) -> Dict[str, Any]:
        """Get git metadata for the current repository state.

        Returns:
            Dictionary with git metadata (SHA, branch, etc.)
        """
        metadata: Dict[str, Any] = {}

        try:
            # Get git SHA
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                env=scrub_child_env(os.environ),
            )
            metadata["git_sha"] = result.stdout.strip()
        except Exception:
            metadata["git_sha"] = "unknown"

        try:
            # Get git branch
            result = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                env=scrub_child_env(os.environ),
            )
            metadata["git_branch"] = result.stdout.strip()
        except Exception:
            metadata["git_branch"] = "unknown"

        try:
            # Check if working directory is clean
            result = subprocess.run(
                ["git", "status", "--porcelain"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                env=scrub_child_env(os.environ),
            )
            metadata["git_clean"] = len(result.stdout.strip()) == 0
        except Exception:
            metadata["git_clean"] = False

        return metadata

    def _get_table_columns(self, conn, table_name: str) -> List[str]:
        """Return list of column names for a given table.

        Uses information_schema (parameterized) as primary, with validated PRAGMA as fallback.

        Args:
            conn: Database connection
            table_name: Table name

        Returns:
            List of column names (lowercase)
        """
        try:
            rows = conn.execute(
                "SELECT LOWER(column_name) AS name FROM information_schema.columns WHERE table_name = ?",
                [table_name],
            ).fetchall()
            return [str(r[0]) for r in rows]
        except Exception:
            try:
                # Fallback to PRAGMA — validate identifier since it can't be parameterized
                if not _VALID_IDENTIFIER_RE.match(table_name):
                    return []
                rows = conn.execute(f"PRAGMA table_info('{table_name}')").fetchall()
                return [str(r[1]).lower() for r in rows]
            except Exception:
                return []

    def _write_formatted_sheet(
        self, writer: pd.ExcelWriter, sheet_name: str, frame: pd.DataFrame
    ) -> None:
        """Write data, preserving the original sampled openpyxl formatting."""
        direct = writer.engine == "xlsxwriter" and (
            sheet_name.startswith("Workforce_") or sheet_name == "Events_Detail"
        )
        if direct:
            rows, columns = frame.shape
            if rows > ExcelFormatter.max_rows or columns > ExcelFormatter.max_cols:
                raise ValueError(
                    f"This sheet is too large! Your sheet size is: {rows}, {columns} "
                    f"Max sheet size is: {ExcelFormatter.max_rows}, {ExcelFormatter.max_cols}"
                )
            writer.book.add_worksheet(sheet_name)
        else:
            frame.to_excel(writer, sheet_name=sheet_name, index=False)
        if writer.engine == "openpyxl":
            self._mark_text_cells(writer.sheets[sheet_name])
            self._format_worksheet(writer.sheets[sheet_name])
            return
        if not direct:
            blank = writer.book.add_format({"num_format": "General"})
            for column, name in enumerate(frame.columns):
                for row in frame[name].isna().to_numpy().nonzero()[0]:
                    writer.sheets[sheet_name].write_blank(
                        int(row) + 1, column, None, blank
                    )
        # Use pandas' actual openpyxl conversions, including missing values,
        # Decimal, timestamps and string truncation, on only the bounded sample.
        with pd.ExcelWriter(io.BytesIO(), engine="openpyxl") as sample_writer:
            frame.head(_AUTOSIZE_SAMPLE_ROWS).to_excel(sample_writer, index=False)
            sample = sample_writer.sheets["Sheet1"]
            self._format_worksheet(sample)
            self._format_xlsxwriter(writer, sheet_name, sample)
        if direct:
            self._write_direct_columns(writer, sheet_name, frame)

    @staticmethod
    def _prepare_excel_column(
        writer: pd.ExcelWriter, sheet: Worksheet, series: pd.Series
    ) -> list[tuple[Callable[..., int], Any, Any]]:
        """Convert a column once; keep pandas conversions for heterogeneous data."""
        blank = writer.book.add_format({"num_format": "General"})
        values = series.tolist()
        missing = series.isna().tolist()
        dtype = series.dtype
        convert: Callable[[Any], Any]
        if pd.api.types.is_bool_dtype(dtype):
            write, convert = sheet.write_boolean, bool
        elif pd.api.types.is_integer_dtype(dtype):
            write, convert = sheet.write_number, int
        elif pd.api.types.is_float_dtype(dtype):
            write, convert = sheet.write_number, float
        else:
            return ExcelExporter._prepare_mixed_column(writer, sheet, values, missing)
        return [
            (
                (sheet.write_blank, None, blank)
                if absent
                else (
                    (sheet.write_string, str(value), None)
                    if pd.api.types.is_float(value) and abs(value) == float("inf")
                    else (write, convert(value), None)
                )
            )
            for value, absent in zip(values, missing)
        ]

    @staticmethod
    def _prepare_mixed_column(
        writer: pd.ExcelWriter,
        sheet: Worksheet,
        values: list[Any],
        missing: list[bool],
    ) -> list[tuple[Callable[..., int], Any, Any]]:
        """Use pandas' scalar conversion contract outside homogeneous numerics."""
        formatter = ExcelFormatter(pd.DataFrame())
        formats: dict[str | None, Format | None] = {None: None}
        blank = writer.book.add_format({"num_format": "General"})
        prepared: list[tuple[Callable[..., int], Any, Any]] = []
        for value, absent in zip(values, missing):
            if absent:
                prepared.append((sheet.write_blank, None, blank))
                continue
            value, fmt = writer._value_with_fmt(formatter._format_value(value))
            if fmt not in formats:
                formats[fmt] = writer.book.add_format({"num_format": fmt})
            if fmt:
                write = sheet.write_number if fmt == "0" else sheet.write_datetime
            elif isinstance(value, str):
                write = sheet.write_string
            elif isinstance(value, bool):
                write = sheet.write_boolean
            else:
                write = sheet.write_number
            # Empty strings are omitted by pandas/xlsxwriter.
            if value != "":
                prepared.append((write, value, formats[fmt]))
            else:
                prepared.append((sheet.write_blank, None, None))
        return prepared

    @staticmethod
    def _write_direct_columns(
        writer: pd.ExcelWriter, sheet_name: str, frame: pd.DataFrame
    ) -> None:
        """Write typed cells without ExcelCell allocation or per-cell style JSON."""
        sheet = writer.sheets[sheet_name]
        for column in range(len(frame.columns)):
            prepared = ExcelExporter._prepare_excel_column(
                writer, sheet, frame.iloc[:, column]
            )
            for row, (write, value, fmt) in enumerate(prepared, 1):
                write(row, column, value, fmt)

    @staticmethod
    def _format_xlsxwriter(
        writer: pd.ExcelWriter, sheet_name: str, sample: Any
    ) -> None:
        """Translate the sampled header, widths and pane to xlsxwriter."""
        sheet = writer.sheets[sheet_name]
        header = writer.book.add_format(
            {
                "bold": True,
                "fg_color": "E6E6FA",
                "align": "center",
                "border": 1,
                "text_wrap": False,
            }
        )
        for index, cell in enumerate(sample[1]):
            if isinstance(cell.value, str):
                sheet.write_string(0, index, cell.value, header)
            else:
                sheet.write(0, index, cell.value, header)
            width = sample.column_dimensions[cell.column_letter].width
            # Xlsxwriter adds five pixels of padding; openpyxl stores the
            # requested OOXML character width directly (default font: 7 px).
            sheet.set_column(index, index, width - 5 / 7)
        sheet.freeze_panes(1, 0)

    def _format_worksheet(self, worksheet) -> None:
        """Apply professional formatting to an Excel worksheet.

        Args:
            worksheet: openpyxl Worksheet object to format
        """
        try:
            from openpyxl.styles import Font, Alignment, PatternFill
            from openpyxl.utils import get_column_letter

            # Header formatting
            header_font = Font(bold=True)
            header_fill = PatternFill(
                start_color="E6E6FA", end_color="E6E6FA", fill_type="solid"
            )

            # Format header row
            for cell in worksheet[1]:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal="center")

            # Auto-size columns from a row sample (header + first N data rows)
            # rather than scanning every cell — see _AUTOSIZE_SAMPLE_ROWS.
            for sample_cells in worksheet.iter_cols(
                max_row=min(worksheet.max_row, _AUTOSIZE_SAMPLE_ROWS + 1)
            ):
                length = max(len(str(cell.value or "")) for cell in sample_cells)
                column_letter = get_column_letter(sample_cells[0].column)
                # Set reasonable max width
                worksheet.column_dimensions[column_letter].width = min(length + 2, 50)

            # Freeze header row
            worksheet.freeze_panes = "A2"

        except ImportError:
            # openpyxl not available, skip formatting
            pass
        except Exception:
            # Formatting failed, continue without formatting
            pass

    def create_comparison_workbook(
        self, scenario_results: Dict[str, Any], output_path: Path
    ) -> None:
        """Create comparison workbook across multiple successful scenarios.

        Args:
            scenario_results: Dictionary mapping scenario names to their results
            output_path: Path for the comparison workbook
        """
        try:
            comparison_data = []

            for scenario_name, result in scenario_results.items():
                db_path = Path(result["database_path"])
                if not db_path.exists():
                    continue

                # Connect to scenario database and extract summary metrics
                scenario_db = DatabaseConnectionManager(db_path)
                with scenario_db.get_connection() as conn:
                    # Get summary metrics for this scenario
                    summary_df = self._calculate_summary_metrics(conn)

                    for row in summary_df.to_dict("records"):
                        comparison_record = {
                            "scenario": scenario_name,
                            "simulation_year": row["simulation_year"],
                            "total_employees": row["total_employees"],
                            "active_employees": row["active_employees"],
                            "enrolled_employees": row["enrolled_employees"],
                            "avg_salary": row["avg_salary"],
                            "total_employee_contributions": row[
                                "total_employee_contributions"
                            ],
                            "total_employer_match": row["total_employer_match"],
                            "avg_deferral_rate": row["avg_deferral_rate"],
                            "execution_time_seconds": result.get(
                                "execution_time_seconds", 0
                            ),
                            "seed": result.get("seed", 0),
                        }
                        comparison_data.append(comparison_record)

            if comparison_data:
                # Create comparison workbook
                comparison_df = pd.DataFrame(comparison_data)

                with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
                    # Main comparison sheet
                    comparison_df = self._sanitize_for_excel(comparison_df)
                    self._write_formatted_sheet(
                        writer, "Scenario_Comparison", comparison_df
                    )

                    # Pivot table by scenario and year
                    pivot_df = comparison_df.pivot_table(
                        index=["simulation_year"],
                        columns=["scenario"],
                        values=["total_employees", "avg_salary", "avg_deferral_rate"],
                        aggfunc="first",
                    )
                    pivot_df = self._sanitize_for_excel(pivot_df)
                    pivot_df.to_excel(writer, sheet_name="Year_by_Scenario_Pivot")
                    self._mark_text_cells(writer.sheets["Year_by_Scenario_Pivot"])

                    # Summary statistics
                    summary_stats = (
                        comparison_df.groupby("scenario")
                        .agg(
                            {
                                "total_employees": ["min", "max", "mean"],
                                "avg_salary": ["min", "max", "mean"],
                                "avg_deferral_rate": ["min", "max", "mean"],
                                "execution_time_seconds": "first",
                            }
                        )
                        .round(2)
                    )
                    summary_stats = self._sanitize_for_excel(summary_stats)
                    summary_stats.to_excel(writer, sheet_name="Scenario_Summary")
                    self._mark_text_cells(writer.sheets["Scenario_Summary"])

                logger.info(
                    "Comparison workbook created with %d data points",
                    len(comparison_data),
                )
            else:
                logger.warning("No comparison data found for scenarios")

        except Exception as e:
            logger.error("Error creating comparison workbook: %s", e)
            raise
