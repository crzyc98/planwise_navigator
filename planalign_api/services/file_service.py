"""File service for census file uploads and validation."""

import logging
import os
import tempfile
from dataclasses import asdict
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

import duckdb

from planalign_orchestrator.census_hourly_rate import (
    HOURLY_RATE_COLUMNS,
    estimate_minimum_wage,
    summarize_hourly_rates,
)
from planalign_orchestrator.config.workforce import parse_optional_iso_date

from .sql_security import (
    ALL_CENSUS_COLUMNS,
    CENSUS_BIRTH_DATE_COLUMNS,
    CENSUS_COMPENSATION_COLUMNS,
    CENSUS_HIRE_DATE_COLUMNS,
    CENSUS_JOB_LEVEL_COLUMNS,
    CENSUS_HOURLY_RATE_COLUMNS,
    CENSUS_HOURS_WORKED_COLUMNS,
    CENSUS_SCHEDULED_HOURS_COLUMNS,
    CENSUS_STATUS_COLUMNS,
    CENSUS_TERMINATION_DATE_COLUMNS,
    SQLSecurityError,
    validate_column_name_from_set,
    validate_file_path_for_sql,
    validate_integer,
)
from .census_as_of import resolve_as_of_date
from .census_hours_analysis import compute_hours_distribution
from .census_schema import (
    BOOLEAN_FALSE_ALIASES,
    BOOLEAN_TRUE_ALIASES,
    CENSUS_DATE_FORMATS,
    FIELDS,
    GROUPED_NUMBER_PATTERN,
    active_filter_sql,
    census_date_order_is_ambiguous,
    matching_census_date_formats,
)
from .client_paths import redact_server_paths
from .mapping_engine import MAX_EXAMPLE_ROWS, row_numbers
from .path_guard import (
    require_unlinked_folder,
    resolve_child_path,
    resolve_workspace_file_path,
)
from .upload_stream import (
    UPLOAD_TEMP_PREFIX,
    is_upload_temp_file,
    remove_stale_upload_files,
    upload_suffix,
)
from .upload_shape import (
    MAX_IMPORT_COLUMNS,
    UploadShapeError,
    too_many_columns_error,
)

logger = logging.getLogger(__name__)


# DuckDB memory for sniffing an uploaded CSV. A 500-column file sniffs in a
# small fraction of this; a file with thousands of columns runs out instead of
# using gigabytes (about 34 KB per column).
CSV_SNIFF_MEMORY_LIMIT = "256MB"
_CSV_READ_OPTIONS = "header=true, auto_detect=true, all_varchar=true"


def _load_census_table(
    conn: duckdb.DuckDBPyConnection, suffix: str, safe_path: str
) -> set[str]:
    """Read the upload into table ``census`` and return its column names.

    Rejects files over ``MAX_IMPORT_COLUMNS`` columns before anything is
    written: Parquet from its schema and a CSV from DuckDB's own sniffer,
    before the table is built, and any file once the table exists.
    """
    if suffix == ".parquet":
        _reject_wide_parquet(conn, safe_path)
        conn.execute(
            f"CREATE TABLE census AS SELECT * FROM read_parquet('{safe_path}')"
        )
    elif suffix == ".csv":
        _reject_wide_csv(safe_path)
        conn.execute(
            f"CREATE TABLE census AS SELECT * FROM read_csv('{safe_path}', {_CSV_READ_OPTIONS})"
        )
    else:
        raise ValueError(f"Unsupported file type: {suffix}")
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'census'"
    ).fetchall()
    if len(rows) > MAX_IMPORT_COLUMNS:
        raise too_many_columns_error()
    return {row[0] for row in rows}


def _reject_wide_parquet(conn: duckdb.DuckDBPyConnection, safe_path: str) -> None:
    """Count the Parquet file's columns from its schema, without reading rows."""
    columns = conn.execute(
        f"DESCRIBE SELECT * FROM read_parquet('{safe_path}')"
    ).fetchall()
    if len(columns) > MAX_IMPORT_COLUMNS:
        raise too_many_columns_error()


def _reject_wide_csv(safe_path: str) -> None:
    """Ask DuckDB's sniffer, with the real read options, how wide the CSV is.

    The sniff runs on its own in-memory connection capped at
    ``CSV_SNIFF_MEMORY_LIMIT``, so the caller's connection settings are never
    changed (DuckDB reports ``memory_limit`` rounded, so it cannot be set back
    exactly). Running out of memory means the file is far too wide. Any other
    sniff error is left for the real read to report, so those files fail
    exactly as they did before.
    """
    sql = f"SELECT len(Columns) FROM sniff_csv('{safe_path}', {_CSV_READ_OPTIONS})"
    try:
        with duckdb.connect(
            ":memory:", config={"memory_limit": CSV_SNIFF_MEMORY_LIMIT}
        ) as sniffer:
            width = _fetchone_scalar(sniffer.execute(sql))
    except duckdb.OutOfMemoryException as exc:
        raise UploadShapeError(
            "The file is too wide to read; at most "
            f"{MAX_IMPORT_COLUMNS} columns are supported."
        ) from exc
    except duckdb.Error:
        logger.debug("CSV sniff failed; the full read reports it", exc_info=True)
        return
    if width > MAX_IMPORT_COLUMNS:
        raise too_many_columns_error()


def _failing_rows(
    conn: duckdb.DuckDBPyConnection, where: str, params: Sequence[str]
) -> tuple[int, str]:
    """How many census rows match ``where``, and the first few as row numbers.

    Rows are named by their position in the uploaded file (1 is the first
    data row), never by cell value, matching the mapped-import messages.
    """
    count = int(
        _fetchone_scalar(
            conn.execute(f"SELECT COUNT(*) FROM census WHERE {where}", list(params))
        )
    )
    if not count:
        return 0, ""
    names = {str(row[0]).lower() for row in conn.execute("DESCRIBE census").fetchall()}
    if "rowid" in names:
        # The file's own rowid column hides the row position.
        return count, "row numbers unavailable: the file has a rowid column"
    positions = [
        int(row[0])
        for row in conn.execute(
            f"SELECT rowid FROM census WHERE {where} "
            f"ORDER BY rowid LIMIT {MAX_EXAMPLE_ROWS}",
            list(params),
        ).fetchall()
    ]
    return count, row_numbers(positions, count)


def _fetchone_scalar(cursor: duckdb.DuckDBPyConnection) -> Any:
    """Fetch the first column of the first row from an executed query.

    Used for aggregate queries (e.g. COUNT(*)) that always return exactly
    one row, so a None result indicates a programming error rather than
    an expected empty result.
    """
    row = cursor.fetchone()
    assert row is not None, "Expected a row from aggregate query"
    return row[0]


HIRE_DATE_SPLIT_PAY_COLUMN = "employee_gross_compensation"


def _starting_workforce_predicate(columns: Sequence[str]) -> Tuple[str, str]:
    """SQL for the rows a run starts with, and a label for that population.

    Mirrors the engine: `stg_census_data` gives a row marked inactive a
    termination date, and `int_baseline_workforce` keeps rows without one.
    """
    predicate = active_filter_sql(columns)
    if "employee_termination_date" in columns:
        predicate += " AND TRY_CAST(employee_termination_date AS DATE) IS NULL"
    known = "active" in columns or "employee_termination_date" in columns
    label = (
        "Employees the run starts with (active, no termination date)"
        if known
        else "All census employees (no active or termination date column)"
    )
    return predicate, label


def _hire_date_split_group(
    headcount: int, pay: float, total_pay: float
) -> Dict[str, Any]:
    """Build one aggregate cohort entry for a hire-date split."""
    return {
        "headcount": headcount,
        "pay": pay,
        "pay_share": pay / total_pay if total_pay > 0 else 0.0,
    }


def _hire_date_split_sql(columns: Sequence[str]) -> Tuple[str, str]:
    """Build the hire-date split SQL and return ``(sql, population)``.

    Reads only the columns `stg_census_data` reads, and de-duplicates on
    `employee_id` the way it does, so the counts agree with a run.
    """
    hire_expr = (
        "TRY_CAST(employee_hire_date AS DATE)"
        if "employee_hire_date" in columns
        else "CAST(NULL AS DATE)"
    )
    pay_expr = (
        "CASE WHEN isfinite(TRY_CAST(employee_gross_compensation AS DOUBLE)) "
        "THEN TRY_CAST(employee_gross_compensation AS DOUBLE) ELSE NULL END"
        if HIRE_DATE_SPLIT_PAY_COLUMN in columns
        else "CAST(NULL AS DOUBLE)"
    )
    starts_pred, population = _starting_workforce_predicate(columns)
    has_id = "employee_id" in columns
    rn_expr = (
        "ROW_NUMBER() OVER (PARTITION BY _emp_id "
        "ORDER BY _hire_date DESC, _pay DESC, _starts DESC)"
        if has_id
        else "1"
    )
    sql = f"""
        WITH typed AS (
          SELECT {"employee_id" if has_id else "NULL"} AS _emp_id,
            {hire_expr} AS _hire_date, {pay_expr} AS _pay, ({starts_pred}) AS _starts
          FROM census
        ),
        deduped AS (
          SELECT _hire_date, COALESCE(_pay, 0.0) AS _pay, _starts
          FROM (SELECT *, {rn_expr} AS _rn FROM typed) WHERE _rn = 1
        )
        SELECT
          COUNT(*) FILTER (WHERE _starts),
          COALESCE(SUM(_pay) FILTER (WHERE _starts), 0.0),
          COUNT(*) FILTER (WHERE _starts AND _hire_date < CAST(? AS DATE)),
          COALESCE(SUM(_pay) FILTER (WHERE _starts AND _hire_date < CAST(? AS DATE)), 0.0),
          COUNT(*) FILTER (WHERE _starts AND _hire_date >= CAST(? AS DATE)),
          COALESCE(SUM(_pay) FILTER (WHERE _starts AND _hire_date >= CAST(? AS DATE)), 0.0),
          COUNT(*) FILTER (WHERE _starts AND _hire_date IS NULL),
          COALESCE(SUM(_pay) FILTER (WHERE _starts AND _hire_date IS NULL), 0.0),
          COUNT(*) FILTER (WHERE _hire_date IS NULL)
        FROM deduped
    """
    return sql, population


def _query_hire_date_split(
    conn: duckdb.DuckDBPyConnection,
    columns: Sequence[str],
    cutoff_date: str,
) -> Dict[str, Any]:
    """Aggregate the starting workforce around an inclusive hire-date cutoff."""
    sql, population = _hire_date_split_sql(columns)
    row = conn.execute(sql, [cutoff_date] * 4).fetchone()
    assert row is not None, "Expected a row from aggregate query"
    total_hc, total_pay = int(row[0]), float(row[1])
    return {
        "cutoff_date": cutoff_date,
        "population": population,
        "pay_column": (
            HIRE_DATE_SPLIT_PAY_COLUMN
            if HIRE_DATE_SPLIT_PAY_COLUMN in columns
            else None
        ),
        "total_headcount": total_hc,
        "total_pay": total_pay,
        "hired_before": _hire_date_split_group(int(row[2]), float(row[3]), total_pay),
        "hired_on_or_after": _hire_date_split_group(
            int(row[4]), float(row[5]), total_pay
        ),
        "missing_hire_date": _hire_date_split_group(
            int(row[6]), float(row[7]), total_pay
        ),
        "census_rows_missing_hire_date": int(row[8]),
    }


class FileService:
    """Service for handling census file uploads and validation."""

    # Required columns for census files
    REQUIRED_COLUMNS = ["employee_id"]

    # Recommended columns (warnings if missing)
    # These match the actual census data schema used by dbt models
    RECOMMENDED_COLUMNS = [
        "employee_id",
        "employee_hire_date",
        "employee_gross_compensation",
        "employee_birth_date",
        "employee_termination_date",
        "active",
    ]

    # Canonical column map: canonical_name -> frozenset of aliases (from sql_security.py)
    _CANONICAL_COLUMN_MAP = {
        "employee_birth_date": CENSUS_BIRTH_DATE_COLUMNS,
        "employee_hire_date": CENSUS_HIRE_DATE_COLUMNS,
        "employee_termination_date": CENSUS_TERMINATION_DATE_COLUMNS,
        "employee_gross_compensation": CENSUS_COMPENSATION_COLUMNS,
        "employee_job_level": CENSUS_JOB_LEVEL_COLUMNS,
        "active": CENSUS_STATUS_COLUMNS,
        "scheduled_hours_per_week": CENSUS_SCHEDULED_HOURS_COLUMNS,
        "hourly_rate": CENSUS_HOURLY_RATE_COLUMNS,
        "hours_worked": CENSUS_HOURS_WORKED_COLUMNS,
    }

    # Flattened alias -> canonical map (excludes canonical names themselves)
    COLUMN_ALIASES: Dict[str, str] = {}
    for _canonical, _aliases in _CANONICAL_COLUMN_MAP.items():
        for _alias in _aliases:
            if _alias != _canonical:
                COLUMN_ALIASES[_alias] = _canonical

    # Critical columns — simulation results are unreliable without these
    CRITICAL_COLUMNS = [
        "employee_hire_date",
        "employee_gross_compensation",
        "employee_birth_date",
    ]

    # Field impact descriptions: column → (severity, impact, suggested_action, default_behavior)
    FIELD_IMPACT_DESCRIPTIONS: Dict[str, Dict[str, str]] = {
        "employee_hire_date": {
            "severity": "critical",
            "impact": "Tenure calculations, new hire identification, turnover modeling, and annualized compensation will not work correctly",
            "action": "Add an employee_hire_date column to your census file",
        },
        "employee_gross_compensation": {
            "severity": "critical",
            "impact": "Compensation-based calculations, merit raises, promotion modeling, HCE determination, and contribution calculations will use defaults or produce inaccurate results",
            "action": "Add an employee_gross_compensation column to your census file",
        },
        "employee_birth_date": {
            "severity": "critical",
            "impact": "Age-based calculations, age band segmentation, HCE determination, and retirement eligibility will not work correctly",
            "action": "Add an employee_birth_date column to your census file",
        },
        "employee_termination_date": {
            "severity": "optional",
            "impact": "Terminated employee identification may be incomplete",
            "action": "Add an employee_termination_date column, or ensure the active column is present",
        },
        "active": {
            "severity": "optional",
            "impact": "Employee active/inactive filtering may be unavailable; all employees will be treated as active",
            "action": "Add an active column to your census file",
        },
    }

    # Critical fields for data quality — nulls in these are errors, not warnings
    DATA_QUALITY_CRITICAL_FIELDS = {
        "employee_id",
        "employee_hire_date",
        "employee_gross_compensation",
        "employee_birth_date",
    }

    # All date column sets combined for DQ checks
    ALL_DATE_COLUMN_SETS = (
        CENSUS_BIRTH_DATE_COLUMNS
        | CENSUS_HIRE_DATE_COLUMNS
        | CENSUS_TERMINATION_DATE_COLUMNS
    )

    # Maximum file size: 100MB
    MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024

    # Supported file extensions
    SUPPORTED_EXTENSIONS = {".parquet", ".csv"}

    BOOLEAN_COLUMNS = tuple(
        field.field_name for field in FIELDS if field.data_type == "boolean"
    )
    DATE_COLUMNS = tuple(
        field.field_name for field in FIELDS if field.data_type == "date"
    )
    DECIMAL_COLUMNS = tuple(
        field.field_name for field in FIELDS if field.data_type == "decimal"
    )

    def __init__(self, workspaces_root: Path):
        """Initialize file service with workspace root directory."""
        self.workspaces_root = workspaces_root

    def _workspace_path(self, workspace_id: str) -> Path:
        """Resolve a contained workspace directory under workspaces_root."""
        return resolve_child_path(
            self.workspaces_root, workspace_id, label="workspace_id"
        )

    def _resolve_workspace_file_path(self, workspace_id: str, file_path: str) -> Path:
        """Validate workspace_id and resolve file_path inside that workspace's folder."""
        return resolve_workspace_file_path(
            self.workspaces_root, workspace_id, file_path
        )

    def _get_data_directory(self, workspace_id: str) -> Path:
        """Get the data directory for a workspace.

        Raises ProtectedPathError when the folder is a symlink.
        """
        data_dir = require_unlinked_folder(
            self.workspaces_root, self._workspace_path(workspace_id) / "data"
        )
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir

    def upload_directory(self, workspace_id: str) -> Path:
        """Where an upload is written before ``save_uploaded_path`` reads it.

        Leftovers from interrupted uploads are removed here first.
        """
        data_dir = self._get_data_directory(workspace_id)
        remove_stale_upload_files(data_dir)
        return data_dir

    def save_uploaded_file(
        self,
        workspace_id: str,
        file_content: bytes,
        filename: str,
        date_formats: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, Dict, str]:
        """``save_uploaded_path`` for an upload already held in memory."""
        suffix = self._checked_suffix(filename)
        self._check_size(len(file_content))
        descriptor, name = tempfile.mkstemp(
            dir=self.upload_directory(workspace_id),
            prefix=UPLOAD_TEMP_PREFIX,
            suffix=suffix,
        )
        source = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(file_content)
            return self.save_uploaded_path(
                workspace_id, source, filename, date_formats=date_formats
            )
        finally:
            source.unlink(missing_ok=True)

    def save_uploaded_path(
        self,
        workspace_id: str,
        source: Path,
        filename: str,
        date_formats: Optional[Dict[str, str]] = None,
    ) -> Tuple[str, Dict, str]:
        """
        Save an uploaded file, normalizing column names and filename.

        Census files are normalized to canonical column names and saved as
        ``data/census.parquet`` regardless of the original filename. The
        caller owns ``source``, a file in ``upload_directory``, and removes it.

        Args:
            workspace_id: The workspace ID
            source: The uploaded file on disk
            filename: Original filename

        Returns:
            Tuple of (relative_path, metadata_dict, absolute_path)

        Raises:
            ValueError: If file is invalid or missing required columns
        """
        suffix = self._checked_suffix(filename)
        self._check_size(source.stat().st_size)

        # Normalize into a staged file of this upload's own, validate it, and
        # only then replace census.parquet, so a rejected upload changes
        # nothing and uploads running at once never share a file.
        data_dir = self.upload_directory(workspace_id)
        canonical_path = data_dir / "census.parquet"
        staged_path = data_dir / f"{UPLOAD_TEMP_PREFIX}{uuid4().hex}.parquet"
        try:
            column_renames = self._normalize_census(
                data_dir, source, suffix, staged_path, date_formats=date_formats
            )
            metadata = self._validated_metadata(staged_path)
            os.replace(staged_path, canonical_path)
        finally:
            staged_path.unlink(missing_ok=True)
        logger.info(f"Saved normalized census to {canonical_path}")

        # Add normalization info to metadata
        metadata["column_renames"] = column_renames
        metadata["original_filename"] = filename

        # Generate auto_mapped structured warnings for each rename
        for rename in column_renames:
            field_info = self.FIELD_IMPACT_DESCRIPTIONS.get(rename["canonical"])
            if field_info:
                metadata["structured_warnings"].append(
                    {
                        "field_name": rename["canonical"],
                        "severity": "info",
                        "warning_type": "auto_mapped",
                        "impact_description": field_info["impact"],
                        "detected_alias": rename["original"],
                        "suggested_action": f"Column '{rename['original']}' was auto-renamed to '{rename['canonical']}'",
                    }
                )

        # Return canonical path
        relative_path = "data/census.parquet"
        absolute_path = str(canonical_path.resolve())

        return relative_path, metadata, absolute_path

    def _validated_metadata(self, staged_path: Path) -> Dict:
        """Parse and validate a normalized census before it is used."""
        try:
            return self._parse_and_validate_file(staged_path)
        except Exception as e:
            raise ValueError(f"Failed to parse file: {redact_server_paths(str(e))}")

    def _normalize_census(
        self,
        data_dir: Path,
        source: Path,
        suffix: str,
        staged_path: Path,
        date_formats: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, str]]:
        """
        Normalize column names and write the census to ``staged_path``.

        Reads the upload into DuckDB, renames alias columns to canonical
        names, normalizes values, and exports parquet.

        Args:
            data_dir: Workspace data directory
            source: The uploaded file, inside ``data_dir``
            suffix: The upload's file type (``.csv`` or ``.parquet``)
            staged_path: Where to write the normalized parquet

        Returns:
            The renames, each ``{"original": alias, "canonical": canonical_name}``
        """
        conn = duckdb.connect(":memory:")
        try:
            safe_source = self._sql_safe_path(source, data_dir, "census upload")
            columns = _load_census_table(conn, suffix, safe_source)
            renames = self._rename_alias_columns(conn, columns)
            self._normalize_employee_ids(conn, columns)
            self._normalize_boolean_columns(conn, columns)
            self._normalize_date_columns(conn, columns, date_formats or {})
            self._normalize_decimal_columns(conn, columns)
            safe_staged = self._sql_safe_path(staged_path, data_dir, "census output")
            conn.execute(f"COPY census TO '{safe_staged}' (FORMAT PARQUET)")
            return renames
        finally:
            conn.close()

    @staticmethod
    def _sql_safe_path(path: Path, data_dir: Path, context: str) -> str:
        try:
            return str(
                validate_file_path_for_sql(path, [data_dir.parent], context=context)
            )
        except SQLSecurityError as e:
            raise ValueError(str(e))

    def _rename_alias_columns(
        self, conn: duckdb.DuckDBPyConnection, columns: set[str]
    ) -> List[Dict[str, str]]:
        """Rename alias columns to their canonical names, in place."""
        renames: List[Dict[str, str]] = []
        for alias, canonical in self.COLUMN_ALIASES.items():
            if alias in columns and canonical not in columns:
                safe_alias = validate_column_name_from_set(
                    alias, set(ALL_CENSUS_COLUMNS), "census alias column"
                )
                safe_canonical = validate_column_name_from_set(
                    canonical,
                    set(ALL_CENSUS_COLUMNS),
                    "census canonical column",
                )
                conn.execute(
                    f'ALTER TABLE census RENAME COLUMN "{safe_alias}" TO "{safe_canonical}"'
                )
                columns.remove(alias)
                columns.add(canonical)
                renames.append({"original": alias, "canonical": canonical})
                logger.info(f"Auto-renamed column '{alias}' to '{canonical}'")
        return renames

    def _check_size(self, size: int) -> None:
        if size > self.MAX_FILE_SIZE_BYTES:
            raise ValueError(
                f"File exceeds maximum size of {self.MAX_FILE_SIZE_BYTES // (1024 * 1024)}MB"
            )

    def _checked_suffix(self, filename: str) -> str:
        """The upload's lower-case suffix; ValueError if it is not supported."""
        suffix = upload_suffix(filename)
        if suffix not in self.SUPPORTED_EXTENSIONS:
            raise ValueError(
                f"Unsupported file type: {suffix}. "
                f"Supported types: {', '.join(self.SUPPORTED_EXTENSIONS)}"
            )
        return suffix

    def _normalize_boolean_columns(
        self, conn: duckdb.DuckDBPyConnection, columns: set[str]
    ) -> None:
        """Normalize canonical census boolean aliases before persisting Parquet."""
        truthy = sorted(BOOLEAN_TRUE_ALIASES)
        falsy = sorted(BOOLEAN_FALSE_ALIASES)
        accepted = [*truthy, *falsy]
        placeholders = ", ".join("?" for _ in accepted)

        for column in self.BOOLEAN_COLUMNS:
            if column not in columns:
                continue
            invalid_count, rows = _failing_rows(
                conn,
                f"NULLIF(TRIM(CAST(\"{column}\" AS VARCHAR)), '') IS NOT NULL "
                f'AND LOWER(TRIM(CAST("{column}" AS VARCHAR))) NOT IN ({placeholders})',
                accepted,
            )
            if invalid_count:
                raise ValueError(
                    f"Column {column!r} contains {invalid_count} unsupported "
                    f"boolean value(s) ({rows}). Use true/false, t/f, "
                    "1/0, yes/no, y/n, or active/inactive."
                )

            truthy_placeholders = ", ".join("?" for _ in truthy)
            self._replace_column(
                conn,
                column=column,
                sql_type="BOOLEAN",
                value_expression=(
                    f"CASE WHEN NULLIF(TRIM(CAST(\"{column}\" AS VARCHAR)), '') IS NULL "
                    f'THEN NULL WHEN LOWER(TRIM(CAST("{column}" AS VARCHAR))) '
                    f"IN ({truthy_placeholders}) THEN TRUE ELSE FALSE END"
                ),
                params=truthy,
            )

    def _normalize_employee_ids(
        self, conn: duckdb.DuckDBPyConnection, columns: set[str]
    ) -> None:
        """Trim employee IDs and reject rows that cannot be identified."""
        if "employee_id" not in columns:
            return
        invalid_count = int(
            _fetchone_scalar(
                conn.execute(
                    'SELECT COUNT(*) FROM census WHERE "employee_id" IS NULL '
                    "OR TRIM(CAST(\"employee_id\" AS VARCHAR)) = ''"
                )
            )
        )
        if invalid_count:
            raise ValueError(
                f"Column 'employee_id' contains {invalid_count} blank or null "
                "employee ID value(s); every census row requires an employee ID."
            )
        self._replace_column(
            conn,
            column="employee_id",
            sql_type="VARCHAR",
            value_expression='TRIM(CAST("employee_id" AS VARCHAR))',
        )

    def _normalize_date_columns(
        self,
        conn: duckdb.DuckDBPyConnection,
        columns: set[str],
        date_formats: Dict[str, str],
    ) -> None:
        """Normalize recognized census date formats to physical DATE columns."""
        types = {row[0]: row[1] for row in conn.execute("DESCRIBE census").fetchall()}
        for column in self.DATE_COLUMNS:
            if column not in columns:
                continue
            column_type = types[column].upper()
            params: List[str] = []
            if column_type.startswith(("DATE", "TIMESTAMP")):
                parse_expression = f'CAST("{column}" AS DATE)'
            else:
                values = [
                    row[0]
                    for row in conn.execute(
                        f'SELECT DISTINCT TRIM(CAST("{column}" AS VARCHAR)) FROM census '
                        f'WHERE "{column}" IS NOT NULL AND TRIM(CAST("{column}" AS VARCHAR)) <> \'\''
                    ).fetchall()
                ]
                formats = matching_census_date_formats(values)
                selected = date_formats.get(column)
                if selected is not None and selected not in CENSUS_DATE_FORMATS:
                    raise ValueError(f"Unsupported date format for column {column!r}")
                if (
                    selected is None
                    and len(formats) > 1
                    and census_date_order_is_ambiguous(values, formats)
                ):
                    raise ValueError(
                        f"Column {column!r} has ambiguous dates. Choose month-first "
                        f"or day-first in the import mapping step. Available formats: {', '.join(formats)}."
                    )
                params = [
                    selected or (formats[0] if formats else CENSUS_DATE_FORMATS[0])
                ]
                parse_expression = f"TRY_STRPTIME(NULLIF(TRIM(CAST(\"{column}\" AS VARCHAR)), ''), ?)::DATE"
            self._reject_unparseable_values(
                conn,
                column=column,
                parsed_expression=parse_expression,
                expected_type="a date",
                params=params,
            )
            self._replace_column(
                conn,
                column=column,
                sql_type="DATE",
                value_expression=parse_expression,
                params=params,
            )

    def _normalize_decimal_columns(
        self, conn: duckdb.DuckDBPyConnection, columns: set[str]
    ) -> None:
        """Normalize supported currency-style census values to DOUBLE columns."""
        types = {row[0]: row[1] for row in conn.execute("DESCRIBE census").fetchall()}
        for column in self.DECIMAL_COLUMNS:
            if column not in columns:
                continue
            if types[column].upper() not in ("VARCHAR", "TEXT"):
                parsed_expression = f'TRY_CAST("{column}" AS DOUBLE)'
                self._reject_unparseable_values(
                    conn,
                    column=column,
                    parsed_expression=parsed_expression,
                    expected_type="a number",
                )
                self._replace_column(
                    conn,
                    column=column,
                    sql_type="DOUBLE",
                    value_expression=parsed_expression,
                )
                continue
            token = f"NULLIF(TRIM(CAST(\"{column}\" AS VARCHAR)), '')"
            unwrapped = (
                f"CASE WHEN LEFT({token}, 1) = '(' AND RIGHT({token}, 1) = ')' "
                f"THEN '-' || SUBSTR({token}, 2, LENGTH({token}) - 2) ELSE {token} END"
            )
            undecorated = f"REGEXP_REPLACE({unwrapped}, '[$€£[:space:]]', '', 'g')"
            parsed_expression = (
                f"CASE WHEN REGEXP_FULL_MATCH({undecorated}, '{GROUPED_NUMBER_PATTERN}') "
                f"THEN TRY_CAST(REPLACE({undecorated}, ',', '') AS DOUBLE) ELSE NULL END"
            )
            self._reject_unparseable_values(
                conn,
                column=column,
                parsed_expression=parsed_expression,
                expected_type="a number",
            )
            self._replace_column(
                conn,
                column=column,
                sql_type="DOUBLE",
                value_expression=parsed_expression,
            )

    @staticmethod
    def _reject_unparseable_values(
        conn: duckdb.DuckDBPyConnection,
        *,
        column: str,
        parsed_expression: str,
        expected_type: str,
        params: Optional[List[str]] = None,
    ) -> None:
        """Raise an actionable upload error when non-empty values do not parse."""
        query_params = params or []
        invalid_clause = (
            f'"{column}" IS NOT NULL '
            f"AND TRIM(CAST(\"{column}\" AS VARCHAR)) <> '' "
            f"AND {parsed_expression} IS NULL"
        )
        invalid_count, rows = _failing_rows(conn, invalid_clause, query_params)
        if not invalid_count:
            return
        raise ValueError(
            f"Column {column!r} contains {invalid_count} value(s) that cannot be "
            f"parsed as {expected_type} ({rows})."
        )

    @staticmethod
    def _replace_column(
        conn: duckdb.DuckDBPyConnection,
        *,
        column: str,
        sql_type: str,
        value_expression: str,
        params: Optional[List[str]] = None,
    ) -> None:
        """Replace a canonical census column with its normalized physical type."""
        temporary = f"__normalized_{column}"
        conn.execute(f'ALTER TABLE census ADD COLUMN "{temporary}" {sql_type}')
        conn.execute(
            f'UPDATE census SET "{temporary}" = {value_expression}', params or []
        )
        conn.execute(f'ALTER TABLE census DROP COLUMN "{column}"')
        conn.execute(f'ALTER TABLE census RENAME COLUMN "{temporary}" TO "{column}"')

    def _parse_and_validate_file(self, file_path: Path) -> Dict:
        """
        Parse a file and return metadata with validation.

        Args:
            file_path: Path to the file

        Returns:
            Dict with row_count, columns, file_size_bytes, validation_warnings,
            structured_warnings, data_quality_warnings

        Raises:
            ValueError: If required columns are missing
        """
        # Validate file path for SQL safety
        try:
            safe_path = validate_file_path_for_sql(
                file_path, [self.workspaces_root], context="census file"
            )
        except SQLSecurityError as e:
            raise ValueError(str(e))

        suffix = file_path.suffix.lower()
        conn = duckdb.connect(":memory:")

        try:
            if suffix == ".parquet":
                conn.execute(
                    f"CREATE TABLE census AS SELECT * FROM read_parquet('{safe_path}')"
                )
            elif suffix == ".csv":
                conn.execute(
                    f"CREATE TABLE census AS SELECT * FROM read_csv('{safe_path}', header=true, auto_detect=true)"
                )
            else:
                raise ValueError(f"Unsupported file type: {suffix}")

            # Get column names
            columns_result = conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'census'"
            ).fetchall()
            columns = [row[0] for row in columns_result]
            warnings: List[str] = []

            # Get row count
            row_count = _fetchone_scalar(conn.execute("SELECT COUNT(*) FROM census"))

            # Check required columns
            missing_required = [
                col for col in self.REQUIRED_COLUMNS if col not in columns
            ]
            if missing_required:
                raise ValueError(
                    f"Missing required column(s): {', '.join(missing_required)}. "
                    f"Found columns: {', '.join(columns)}"
                )

            # Check recommended columns and build structured warnings
            structured_warnings: List[Dict[str, Optional[str]]] = []
            for col in self.RECOMMENDED_COLUMNS:
                if col not in columns:
                    # Check if an alias exists in the file
                    alias_found = None
                    for alias, expected in self.COLUMN_ALIASES.items():
                        if expected == col and alias in columns:
                            alias_found = alias
                            break

                    # Get impact description metadata
                    field_info = self.FIELD_IMPACT_DESCRIPTIONS.get(col)

                    if alias_found:
                        warnings.append(
                            f"Column '{alias_found}' found - consider renaming to '{col}' for consistency"
                        )
                        if field_info:
                            structured_warnings.append(
                                {
                                    "field_name": col,
                                    "severity": field_info["severity"],
                                    "warning_type": "alias_found",
                                    "impact_description": field_info["impact"],
                                    "detected_alias": alias_found,
                                    "suggested_action": f"Rename column '{alias_found}' to '{col}' for full compatibility",
                                }
                            )
                    else:
                        warnings.append(f"Recommended column missing: {col}")
                        if field_info:
                            structured_warnings.append(
                                {
                                    "field_name": col,
                                    "severity": field_info["severity"],
                                    "warning_type": "missing",
                                    "impact_description": field_info["impact"],
                                    "detected_alias": None,
                                    "suggested_action": field_info["action"],
                                }
                            )

            # Run row-level data quality checks
            data_quality_warnings = self._run_data_quality_checks(
                conn, columns, row_count
            )

            hourly_rates = summarize_hourly_rates(conn, "census", columns)
            return {
                "row_count": row_count,
                "columns": columns,
                "hourly_rate_summary": asdict(hourly_rates) if hourly_rates else None,
                "file_size_bytes": file_path.stat().st_size,
                "validation_warnings": warnings,
                "structured_warnings": structured_warnings,
                "data_quality_warnings": data_quality_warnings,
            }
        except SQLSecurityError:
            raise
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Failed to read file: {redact_server_paths(str(e))}")
        finally:
            conn.close()

    def _run_data_quality_checks(
        self, conn: duckdb.DuckDBPyConnection, columns: List[str], row_count: int
    ) -> List[Dict]:
        """Run row-level data quality checks on the loaded census table."""
        if row_count == 0:
            return []

        warnings: List[Dict] = []

        try:
            warnings.extend(self._check_null_empty(conn, columns, row_count))
            warnings.extend(self._check_date_quality(conn, columns, row_count))
            warnings.extend(self._check_numeric_quality(conn, columns, row_count))
        except Exception as e:
            logger.warning(f"Data quality checks failed (non-fatal): {e}")

        return warnings

    def _check_null_empty(
        self, conn: duckdb.DuckDBPyConnection, columns: List[str], row_count: int
    ) -> List[Dict]:
        """Check for null or empty values in recommended columns."""
        warnings: List[Dict] = []

        for col in self.RECOMMENDED_COLUMNS:
            if col not in columns:
                continue

            try:
                # Get count of affected rows
                affected_count = _fetchone_scalar(conn.execute(f"""
                    SELECT COUNT(*) FROM (
                        SELECT CAST("{col}" AS VARCHAR) AS val FROM census
                    ) WHERE val IS NULL OR TRIM(val) = ''
                """))
                if affected_count == 0:
                    continue

                # Get up to 5 sample rows
                sample_rows = conn.execute(f"""
                    SELECT rn FROM (
                        SELECT ROW_NUMBER() OVER () AS rn, CAST("{col}" AS VARCHAR) AS val
                        FROM census
                    ) WHERE val IS NULL OR TRIM(val) = ''
                    ORDER BY rn
                    LIMIT 5
                """).fetchall()

                samples = [{"row_number": row[0]} for row in sample_rows]

                severity = (
                    "error" if col in self.DATA_QUALITY_CRITICAL_FIELDS else "warning"
                )
                pct = round((affected_count / row_count) * 100, 1)

                warnings.append(
                    {
                        "field_name": col,
                        "check_type": "null_or_empty",
                        "severity": severity,
                        "affected_count": affected_count,
                        "total_count": row_count,
                        "affected_percentage": pct,
                        "message": f"{affected_count} of {row_count} rows ({pct}%) have null or empty {col}",
                        "samples": samples,
                        "suggested_action": f"Review and fill in missing {col} values in your census file",
                    }
                )
            except Exception as e:
                logger.debug(f"Null check failed for column {col}: {e}")

        return warnings

    def _check_date_quality(
        self, conn: duckdb.DuckDBPyConnection, columns: List[str], row_count: int
    ) -> List[Dict]:
        """Check for unparseable dates in date columns."""
        warnings: List[Dict] = []

        for col in columns:
            if col not in self.ALL_DATE_COLUMN_SETS:
                continue

            try:
                # Check for values that are non-null strings but fail date parsing
                affected_count = _fetchone_scalar(conn.execute(f"""
                    SELECT COUNT(*) FROM (
                        SELECT CAST("{col}" AS VARCHAR) AS val FROM census
                    ) WHERE val IS NOT NULL AND TRIM(val) != ''
                      AND TRY_CAST(val AS DATE) IS NULL
                """))
                if affected_count == 0:
                    continue

                # Get up to 5 samples
                sample_rows = conn.execute(f"""
                    SELECT rn FROM (
                        SELECT ROW_NUMBER() OVER () AS rn, CAST("{col}" AS VARCHAR) AS val
                        FROM census
                    ) WHERE val IS NOT NULL AND TRIM(val) != ''
                      AND TRY_CAST(val AS DATE) IS NULL
                    ORDER BY rn
                    LIMIT 5
                """).fetchall()

                samples = [{"row_number": row[0]} for row in sample_rows]

                pct = round((affected_count / row_count) * 100, 1)

                warnings.append(
                    {
                        "field_name": col,
                        "check_type": "unparseable_date",
                        "severity": "error",
                        "affected_count": affected_count,
                        "total_count": row_count,
                        "affected_percentage": pct,
                        "message": f"{affected_count} of {row_count} rows ({pct}%) have unparseable dates in {col}",
                        "samples": samples,
                        "suggested_action": f"Use a consistent date format (YYYY-MM-DD recommended) for {col}",
                    }
                )
            except Exception as e:
                logger.debug(f"Date quality check failed for column {col}: {e}")

        return warnings

    def _check_numeric_quality(
        self, conn: duckdb.DuckDBPyConnection, columns: List[str], row_count: int
    ) -> List[Dict]:
        """Check for negative or zero values in compensation columns."""
        warnings: List[Dict] = []

        for col in columns:
            if col not in CENSUS_COMPENSATION_COLUMNS:
                continue

            try:
                affected_count = _fetchone_scalar(conn.execute(f"""
                    SELECT COUNT(*) FROM (
                        SELECT TRY_CAST("{col}" AS DOUBLE) AS num_val FROM census
                    ) WHERE num_val IS NOT NULL AND num_val <= 0
                """))
                if affected_count == 0:
                    continue

                # Get up to 5 samples
                sample_rows = conn.execute(f"""
                    SELECT rn FROM (
                        SELECT ROW_NUMBER() OVER () AS rn,
                               CAST("{col}" AS VARCHAR) AS val,
                               TRY_CAST("{col}" AS DOUBLE) AS num_val
                        FROM census
                    ) WHERE num_val IS NOT NULL AND num_val <= 0
                    ORDER BY rn
                    LIMIT 5
                """).fetchall()

                samples = [{"row_number": row[0]} for row in sample_rows]

                pct = round((affected_count / row_count) * 100, 1)

                warnings.append(
                    {
                        "field_name": col,
                        "check_type": "negative_value",
                        "severity": "warning",
                        "affected_count": affected_count,
                        "total_count": row_count,
                        "affected_percentage": pct,
                        "message": f"{affected_count} of {row_count} rows ({pct}%) have zero or negative {col}",
                        "samples": samples,
                        "suggested_action": f"Verify that {col} values are positive annual compensation amounts",
                    }
                )
            except Exception as e:
                logger.debug(f"Numeric quality check failed for column {col}: {e}")

        return warnings

    def validate_path(self, workspace_id: str, file_path: str) -> Dict:
        """
        Validate a file path and return metadata.

        Args:
            workspace_id: The workspace ID
            file_path: File path (relative to workspace or absolute)

        Returns:
            Dict with validation result and metadata
        """
        # Resolve path
        resolved = self._resolve_workspace_file_path(workspace_id, file_path)

        # Check existence
        if not resolved.exists():
            return {
                "valid": False,
                "exists": False,
                "readable": False,
                "error_message": f"File not found: {file_path}",
            }

        # Check it's a file
        if not resolved.is_file():
            return {
                "valid": False,
                "exists": True,
                "readable": False,
                "error_message": f"Path is not a file: {file_path}",
            }

        # Check extension
        suffix = resolved.suffix.lower()
        if suffix not in self.SUPPORTED_EXTENSIONS:
            return {
                "valid": False,
                "exists": True,
                "readable": False,
                "error_message": f"Unsupported file type: {suffix}",
            }

        # Try to parse and validate
        try:
            metadata = self._parse_and_validate_file(resolved)
            return {
                "valid": True,
                "exists": True,
                "readable": True,
                "file_size_bytes": metadata["file_size_bytes"],
                "row_count": metadata["row_count"],
                "columns": metadata["columns"],
                "last_modified": datetime.fromtimestamp(resolved.stat().st_mtime),
                "validation_warnings": metadata.get("validation_warnings", []),
                "structured_warnings": metadata.get("structured_warnings", []),
                "data_quality_warnings": metadata.get("data_quality_warnings", []),
            }
        except ValueError as e:
            return {
                "valid": False,
                "exists": True,
                "readable": False,
                "error_message": str(e),
            }
        except Exception as e:
            logger.error(f"Unexpected error validating file: {e}")
            return {
                "valid": False,
                "exists": True,
                "readable": False,
                "error_message": f"Failed to read file: {redact_server_paths(str(e))}",
            }

    def list_workspace_files(self, workspace_id: str) -> List[Dict]:
        """
        List all census files in a workspace's data directory.

        Args:
            workspace_id: The workspace ID

        Returns:
            List of file info dicts
        """
        data_dir = self._workspace_path(workspace_id) / "data"
        if not data_dir.exists():
            return []

        files = []
        for file_path in data_dir.iterdir():
            if (
                file_path.is_file()
                and file_path.suffix.lower() in self.SUPPORTED_EXTENSIONS
                and not is_upload_temp_file(file_path)
            ):
                try:
                    stat = file_path.stat()
                    files.append(
                        {
                            "name": file_path.name,
                            "path": f"data/{file_path.name}",
                            "size_bytes": stat.st_size,
                            "modified_at": datetime.fromtimestamp(stat.st_mtime),
                        }
                    )
                except Exception as e:
                    logger.warning(f"Failed to stat file {file_path}: {e}")

        return sorted(files, key=lambda f: f["name"])

    def analyze_age_distribution(
        self,
        workspace_id: str,
        file_path: str,
        as_of_date: Optional[date] = None,
    ) -> Dict:
        """
        Analyze age distribution from census data, focusing on recent hires.

        Filters to employees hired in the last 12 months to get an accurate
        picture of current hiring patterns rather than overall workforce age.

        Args:
            workspace_id: The workspace ID
            file_path: File path (relative to workspace or absolute)

        Returns:
            Dict with age distribution buckets and weights
        """
        # Resolve and check containment before touching the filesystem
        resolved = self._resolve_workspace_file_path(workspace_id, file_path)

        if not resolved.exists():
            raise ValueError(f"File not found: {file_path}")

        # Validate file path for SQL safety
        safe_path = validate_file_path_for_sql(
            resolved, [self.workspaces_root], context="census file"
        )

        # Read the file using DuckDB
        suffix = resolved.suffix.lower()
        conn = duckdb.connect(":memory:")

        try:
            if suffix == ".parquet":
                conn.execute(
                    f"CREATE TABLE census AS SELECT * FROM read_parquet('{safe_path}')"
                )
            elif suffix == ".csv":
                conn.execute(
                    f"CREATE TABLE census AS SELECT * FROM read_csv('{safe_path}', header=true, auto_detect=true)"
                )
            else:
                raise ValueError(f"Unsupported file type: {suffix}")

            # Get column names
            columns_result = conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'census'"
            ).fetchall()
            columns = [row[0] for row in columns_result]

            # Find birth date column (validate against allowlist)
            birth_date_col = None
            for col_name in CENSUS_BIRTH_DATE_COLUMNS:
                if col_name in columns:
                    birth_date_col = validate_column_name_from_set(
                        col_name, set(CENSUS_BIRTH_DATE_COLUMNS), "birth date column"
                    )
                    break

            if not birth_date_col:
                raise ValueError(
                    "Census file must contain a birth date column "
                    "(employee_birth_date, birth_date, birthdate, or dob)"
                )

            # Find hire date column (validate against allowlist)
            hire_date_col = None
            for col_name in CENSUS_HIRE_DATE_COLUMNS:
                if col_name in columns:
                    hire_date_col = validate_column_name_from_set(
                        col_name, set(CENSUS_HIRE_DATE_COLUMNS), "hire date column"
                    )
                    break

            term_date_col = next(
                (
                    validate_column_name_from_set(
                        column,
                        set(CENSUS_TERMINATION_DATE_COLUMNS),
                        "termination date column",
                    )
                    for column in CENSUS_TERMINATION_DATE_COLUMNS
                    if column in columns
                ),
                None,
            )
            resolved_as_of = resolve_as_of_date(
                conn, hire_date_col, term_date_col, as_of_date
            )

            # Filter to active employees if status column exists
            if "active" in columns:
                conn.execute(
                    f"DELETE FROM census WHERE NOT {active_filter_sql(columns)}"
                )
            elif "status" in columns:
                conn.execute("DELETE FROM census WHERE LOWER(status) != 'active'")

            # Check if we should filter to recent hires
            recent_hires_only = False
            recent_year = None

            if hire_date_col:
                # Find the most recent calendar year with hires
                max_hire_date_result = conn.execute(
                    f"SELECT MAX(CAST({hire_date_col} AS DATE)) FROM census"
                ).fetchone()
                max_hire_date = (
                    max_hire_date_result[0] if max_hire_date_result else None
                )

                if max_hire_date:
                    recent_year = validate_integer(
                        max_hire_date.year, min_val=1900, max_val=2100, context="year"
                    )
                    # Check if we have enough recent hires using parameterized query
                    recent_count = _fetchone_scalar(
                        conn.execute(
                            f"SELECT COUNT(*) FROM census WHERE YEAR(CAST({hire_date_col} AS DATE)) = ?",
                            [recent_year],
                        )
                    )

                    if recent_count >= 10:
                        conn.execute(
                            f"DELETE FROM census WHERE YEAR(CAST({hire_date_col} AS DATE)) != ?",
                            [recent_year],
                        )
                        recent_hires_only = True

            # Calculate ages using validated column names
            conn.execute("ALTER TABLE census ADD COLUMN _age INTEGER")
            if recent_hires_only and hire_date_col:
                # Age at time of hire
                conn.execute(f"""
                    UPDATE census SET _age = FLOOR(
                        DATEDIFF('day', CAST({birth_date_col} AS DATE), CAST({hire_date_col} AS DATE)) / 365.25
                    )
                """)
            else:
                # Current age using parameterized date
                conn.execute(
                    f"""
                    UPDATE census SET _age = FLOOR(
                        DATEDIFF('day', CAST({birth_date_col} AS DATE), ?::DATE) / 365.25
                    )
                    """,
                    [resolved_as_of.date.isoformat()],
                )

            # Define age buckets matching our seed structure
            age_buckets = [
                (22, 0, 24, "Recent college graduates"),
                (25, 24, 27, "Early career"),
                (28, 27, 30, "Established early career"),
                (32, 30, 34, "Mid-career switchers"),
                (35, 34, 38, "Experienced hires"),
                (40, 38, 43, "Senior experienced"),
                (45, 43, 48, "Mature professionals"),
                (50, 48, 100, "Late career changes"),
            ]

            total_count = _fetchone_scalar(conn.execute("SELECT COUNT(*) FROM census"))
            if total_count == 0:
                raise ValueError(
                    "No employees found. "
                    + ("No hires in the last 12 months." if hire_date_col else "")
                )

            distribution = []
            for target_age, min_age, max_age, description in age_buckets:
                # Use parameterized query for age range
                count = _fetchone_scalar(
                    conn.execute(
                        "SELECT COUNT(*) FROM census WHERE _age >= ? AND _age < ?",
                        [min_age, max_age],
                    )
                )
                weight = round(count / total_count, 4) if total_count > 0 else 0

                distribution.append(
                    {
                        "age": target_age,
                        "weight": weight,
                        "description": description,
                        "count": count,
                    }
                )

            # Normalize weights to sum to 1.0
            total_weight = sum(d["weight"] for d in distribution)
            if total_weight > 0:
                for d in distribution:
                    d["weight"] = round(d["weight"] / total_weight, 4)

            return {
                "total_employees": total_count,
                "recent_hires_only": recent_hires_only,
                "analysis_type": (
                    f"New hires from {recent_year}"
                    if recent_hires_only
                    else "All employees (no recent hire data)"
                ),
                "distribution": distribution,
                "source_file": Path(file_path).name,
                "as_of_date": resolved_as_of.date.isoformat(),
                "as_of_date_source": resolved_as_of.source,
                "fallback_notice": (
                    "Used age as of the census date because a recent-hire cohort "
                    "was not available."
                    if not recent_hires_only
                    else None
                ),
            }
        finally:
            conn.close()

    def _load_census_table(
        self, conn: duckdb.DuckDBPyConnection, workspace_id: str, file_path: str
    ) -> List[str]:
        """Load a census file into table ``census`` and return its column names.

        Raises ValueError for a missing or unsupported file, and SQLSecurityError
        for a path outside the workspace or unsafe for SQL.
        """
        resolved = self._resolve_workspace_file_path(workspace_id, file_path)

        if not resolved.exists():
            raise ValueError(f"File not found: {file_path}")

        safe_path = validate_file_path_for_sql(
            resolved, [self.workspaces_root], context="census file"
        )

        suffix = resolved.suffix.lower()
        if suffix == ".parquet":
            conn.execute(
                f"CREATE TABLE census AS SELECT * FROM read_parquet('{safe_path}')"
            )
        elif suffix == ".csv":
            conn.execute(
                f"CREATE TABLE census AS SELECT * FROM read_csv('{safe_path}', header=true, auto_detect=true)"
            )
        else:
            raise ValueError(f"Unsupported file type: {suffix}")

        columns_result = conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'census'"
        ).fetchall()
        return [row[0] for row in columns_result]

    def _load_active_census(
        self, conn: duckdb.DuckDBPyConnection, workspace_id: str, file_path: str
    ) -> List[str]:
        """Load a census file's active employees into table ``census``.

        Returns the census columns. Raises ValueError for a missing, unsafe or
        unsupported file.
        """
        columns = self._load_census_table(conn, workspace_id, file_path)

        # Filter to active employees if status column exists
        if "active" in columns:
            conn.execute(f"DELETE FROM census WHERE NOT {active_filter_sql(columns)}")
        elif "status" in columns:
            conn.execute("DELETE FROM census WHERE LOWER(status) != 'active'")
        return columns

    def analyze_hire_date_split(
        self,
        workspace_id: str,
        file_path: str,
        cutoff_date: str,
    ) -> Dict[str, Any]:
        """Split the workforce a run starts with around an inclusive hire-date cutoff (#1428).

        Parses hire dates with ``TRY_CAST(... AS DATE)`` and deduplicates by
        ``employee_id`` (most recent hire date, then highest pay) as
        ``stg_census_data.sql`` does, then keeps rows marked active with no
        termination date. Also counts every deduplicated row with no hire
        date. Returns aggregates only.
        """
        validated_cutoff = parse_optional_iso_date(
            cutoff_date, field="cutoff_date", allow_blank=False
        )
        if validated_cutoff is None:
            raise ValueError("cutoff_date must be a valid ISO date (YYYY-MM-DD)")
        conn = duckdb.connect(":memory:")
        try:
            columns = self._load_census_table(conn, workspace_id, file_path)
            return _query_hire_date_split(conn, columns, validated_cutoff)
        finally:
            conn.close()

    def analyze_minimum_wage(
        self,
        workspace_id: str,
        file_path: str,
        steps: Sequence[Tuple[float, date]],
    ) -> Dict[str, Any]:
        """Preview minimum wage steps on a census's active employees (#1231).

        Rates come from the census file itself, with the same precedence and
        bounds as the import report, so censuses imported before hourly rates
        were reported (#1230) are covered too. No steps are estimated when the
        census has no hourly columns.
        """
        conn = duckdb.connect(":memory:")
        try:
            columns = self._load_active_census(conn, workspace_id, file_path)
            headcount = _fetchone_scalar(conn.execute("SELECT COUNT(*) FROM census"))
            summary = summarize_hourly_rates(conn, "census", columns)
            estimates = (
                estimate_minimum_wage(conn, "census", columns, steps) if summary else []
            )
        finally:
            conn.close()
        return {
            "headcount": headcount,
            "hourly_rate_summary": asdict(summary) if summary else None,
            "columns_needed": list(HOURLY_RATE_COLUMNS),
            "steps": [asdict(estimate) for estimate in estimates],
        }

    def analyze_part_time_pct(self, workspace_id: str, file_path: str) -> Dict:
        """Analyze the part-time percentage (<1,000 annualized hours) of a census file."""
        result = self.analyze_hours_distribution(workspace_id, file_path)
        return {
            "column_present": result["column_present"],
            "headcount": result["headcount"],
            "part_time_count": result["part_time_count"],
            "part_time_pct": result["part_time_pct"],
        }

    def analyze_hours_distribution(
        self,
        workspace_id: str,
        file_path: str,
        *,
        census_pay_basis: str = "earnings",
    ) -> Dict:
        """Analyze annual-hours bands and empirical pay factors from census data."""
        conn = duckdb.connect(":memory:")
        try:
            columns = self._load_census_table(conn, workspace_id, file_path)
            return compute_hours_distribution(
                conn, columns, census_pay_basis=census_pay_basis
            )
        finally:
            conn.close()

    def analyze_compensation_by_level(
        self,
        workspace_id: str,
        file_path: str,
        lookback_years: int = 4,
        *,
        full_time_only: bool = False,
    ) -> Dict:
        """
        Analyze compensation ranges from census data.

        If job level column exists, calculates stats by level.
        Otherwise, provides overall compensation distribution with percentile bands
        that can inform job level boundaries.

        For new hire compensation targeting, focuses on recent hires (within lookback_years)
        to get more relevant market-rate data.

        Args:
            workspace_id: The workspace ID
            file_path: File path (relative to workspace or absolute)
            lookback_years: Number of years to look back for recent hires (default 4)

        Returns:
            Dict with compensation statistics (by level if available)
        """
        # Validate lookback_years
        lookback_years = validate_integer(
            lookback_years, min_val=0, max_val=50, context="lookback_years"
        )

        # Resolve and check containment before touching the filesystem
        resolved = self._resolve_workspace_file_path(workspace_id, file_path)

        if not resolved.exists():
            raise ValueError(f"File not found: {file_path}")

        # Validate file path for SQL safety
        safe_path = validate_file_path_for_sql(
            resolved, [self.workspaces_root], context="census file"
        )

        # Read the file using DuckDB
        suffix = resolved.suffix.lower()
        conn = duckdb.connect(":memory:")

        try:
            if suffix == ".parquet":
                conn.execute(
                    f"CREATE TABLE census AS SELECT * FROM read_parquet('{safe_path}')"
                )
            elif suffix == ".csv":
                conn.execute(
                    f"CREATE TABLE census AS SELECT * FROM read_csv('{safe_path}', header=true, auto_detect=true)"
                )
            else:
                raise ValueError(f"Unsupported file type: {suffix}")

            # Get column names
            columns_result = conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'census'"
            ).fetchall()
            columns = [row[0] for row in columns_result]

            # Find compensation column (validate against allowlist)
            comp_col = None
            for col_name in CENSUS_COMPENSATION_COLUMNS:
                if col_name in columns:
                    comp_col = validate_column_name_from_set(
                        col_name,
                        set(CENSUS_COMPENSATION_COLUMNS),
                        "compensation column",
                    )
                    break

            if not comp_col:
                raise ValueError(
                    "Census file must contain a compensation column "
                    "(employee_gross_compensation, annual_salary, compensation, salary, or base_salary)"
                )

            # Find level column (optional - validate against allowlist)
            level_col = None
            for col_name in CENSUS_JOB_LEVEL_COLUMNS:
                if col_name in columns:
                    level_col = validate_column_name_from_set(
                        col_name, set(CENSUS_JOB_LEVEL_COLUMNS), "job level column"
                    )
                    break

            # Find hire date column for recent hires analysis (validate against allowlist)
            hire_date_col = None
            for col_name in CENSUS_HIRE_DATE_COLUMNS:
                if col_name in columns:
                    hire_date_col = validate_column_name_from_set(
                        col_name, set(CENSUS_HIRE_DATE_COLUMNS), "hire date column"
                    )
                    break

            # Add working columns for compensation using validated column names
            conn.execute("ALTER TABLE census ADD COLUMN _compensation DOUBLE")
            conn.execute(
                f"UPDATE census SET _compensation = CAST({comp_col} AS DOUBLE)"
            )
            if level_col:
                conn.execute("ALTER TABLE census ADD COLUMN _level INTEGER")
                conn.execute(f"UPDATE census SET _level = CAST({level_col} AS INTEGER)")

            # Filter to active employees if status column exists
            if "active" in columns:
                conn.execute(
                    f"DELETE FROM census WHERE NOT {active_filter_sql(columns)}"
                )
            elif "status" in columns:
                conn.execute("DELETE FROM census WHERE LOWER(status) != 'active'")

            # Try to parse hire dates and annualize compensation
            recent_hires_only = False
            lookback_description = None
            annualized = False

            if hire_date_col:
                try:
                    conn.execute("ALTER TABLE census ADD COLUMN _hire_date DATE")
                    conn.execute(
                        f"UPDATE census SET _hire_date = CAST({hire_date_col} AS DATE)"
                    )

                    # Find the "census date" - assume it's the max hire date or end of that year
                    max_hire_date_result = conn.execute(
                        "SELECT MAX(_hire_date) FROM census"
                    ).fetchone()
                    max_hire_date = (
                        max_hire_date_result[0] if max_hire_date_result else None
                    )

                    if max_hire_date:
                        # Assume census is from end of the year of the most recent hire
                        census_year = validate_integer(
                            max_hire_date.year,
                            min_val=1900,
                            max_val=2100,
                            context="year",
                        )
                        census_date = date(census_year, 12, 31)
                        census_date_str = census_date.isoformat()

                        # Calculate days worked and annualize compensation using parameterized queries
                        conn.execute(
                            "ALTER TABLE census ADD COLUMN _days_worked INTEGER"
                        )
                        conn.execute(
                            """
                            UPDATE census SET _days_worked = CASE
                                WHEN YEAR(_hire_date) = ?
                                THEN LEAST(365, GREATEST(1, DATEDIFF('day', _hire_date, ?::DATE)))
                                ELSE 365
                            END
                            """,
                            [census_year, census_date_str],
                        )

                        conn.execute("""
                            UPDATE census SET _compensation = CASE
                                WHEN _days_worked < 365 THEN _compensation * 365.0 / _days_worked
                                ELSE _compensation
                            END
                        """)
                        annualized = True

                        # Now filter to recent hires if requested
                        if lookback_years > 0:
                            cutoff_date = max_hire_date - timedelta(
                                days=lookback_years * 365
                            )
                            cutoff_date_str = cutoff_date.isoformat()
                            recent_count = _fetchone_scalar(
                                conn.execute(
                                    "SELECT COUNT(*) FROM census WHERE _hire_date >= ?",
                                    [cutoff_date_str],
                                )
                            )

                            # Need enough data for meaningful analysis (at least 20 employees)
                            if recent_count >= 20:
                                conn.execute(
                                    "DELETE FROM census WHERE _hire_date < ?",
                                    [cutoff_date_str],
                                )
                                recent_hires_only = True
                                lookback_description = f"Hires from last {lookback_years} years ({recent_count} employees, annualized)"
                            else:
                                lookback_description = f"All employees (only {recent_count} recent hires found, need 20+)"
                except SQLSecurityError:
                    raise
                except Exception:
                    # Can't parse dates, skip hire date processing
                    pass

            # Filter out invalid compensation (after annualization)
            conn.execute(
                "DELETE FROM census WHERE _compensation <= 0 OR _compensation >= 2000000"
            )

            # Optionally restrict to full-time employees (>= 1,750 annual hours)
            # so ranges are FTE-normalized when hours-based pay scaling is enabled.
            if full_time_only:
                sched_col = next(
                    (
                        validate_column_name_from_set(
                            c,
                            set(CENSUS_SCHEDULED_HOURS_COLUMNS),
                            "scheduled hours column",
                        )
                        for c in CENSUS_SCHEDULED_HOURS_COLUMNS
                        if c in columns
                    ),
                    None,
                )
                worked_col = next(
                    (
                        validate_column_name_from_set(
                            c,
                            set(CENSUS_HOURS_WORKED_COLUMNS),
                            "hours worked column",
                        )
                        for c in CENSUS_HOURS_WORKED_COLUMNS
                        if c in columns
                    ),
                    None,
                )
                ft_pred: Optional[str] = None
                if sched_col:
                    ft_pred = f"(TRY_CAST({sched_col} AS DOUBLE) IS NULL OR TRY_CAST({sched_col} AS DOUBLE) * 52.0 >= 1750.0)"
                elif worked_col:
                    worked_expr = (
                        f"CASE WHEN _days_worked < 365 AND _days_worked >= 30 "
                        f"THEN LEAST(2080.0, TRY_CAST({worked_col} AS DOUBLE) * 365.0 / _days_worked) "
                        f"ELSE TRY_CAST({worked_col} AS DOUBLE) END"
                        if annualized
                        else f"TRY_CAST({worked_col} AS DOUBLE)"
                    )
                    ft_pred = f"(TRY_CAST({worked_col} AS DOUBLE) IS NULL OR TRY_CAST({worked_col} AS DOUBLE) <= 0 OR ({worked_expr}) >= 1750.0)"

                if ft_pred:
                    ft_count = _fetchone_scalar(
                        conn.execute(f"SELECT COUNT(*) FROM census WHERE {ft_pred}")
                    )
                    if ft_count and ft_count >= 10:
                        conn.execute(f"DELETE FROM census WHERE NOT ({ft_pred})")
                        suffix_note = "full-time only (>= 1,750 hrs/yr)"
                        lookback_description = (
                            f"{lookback_description}; {suffix_note}"
                            if lookback_description
                            else f"All employees ({suffix_note})"
                        )

            total_count = _fetchone_scalar(conn.execute("SELECT COUNT(*) FROM census"))
            if total_count == 0:
                raise ValueError("No employees with valid compensation data found")

            # If we have level data, calculate by level
            if level_col:
                level_stats = conn.execute("""
                    SELECT
                        _level,
                        MIN(_compensation) as min_comp,
                        MAX(_compensation) as max_comp,
                        MEDIAN(_compensation) as median_comp,
                        QUANTILE_CONT(_compensation, 0.25) as p25_comp,
                        QUANTILE_CONT(_compensation, 0.75) as p75_comp,
                        AVG(_compensation) as avg_comp,
                        COUNT(*) as employee_count
                    FROM census
                    WHERE _level IS NOT NULL
                    GROUP BY _level
                    ORDER BY _level
                """).fetchall()

                levels = []
                level_names = {
                    1: "Staff",
                    2: "Manager",
                    3: "Sr Manager",
                    4: "Director",
                    5: "VP",
                }

                for row in level_stats:
                    level_id = row[0]
                    # Use P25-P75 as the recommended hiring range (more robust than min/max)
                    recommended_min = row[4]  # p25_comp
                    recommended_max = row[5]  # p75_comp
                    levels.append(
                        {
                            "level": level_id,
                            "name": level_names.get(level_id, f"Level {level_id}"),
                            "employee_count": row[7],
                            # Raw min/max for reference
                            "raw_min_compensation": round(row[1], 2),
                            "raw_max_compensation": round(row[2], 2),
                            # Recommended range (P25-P75) for new hire targeting
                            "min_compensation": round(recommended_min, 2),
                            "max_compensation": round(recommended_max, 2),
                            "median_compensation": round(row[3], 2),
                            "p25_compensation": round(row[4], 2),
                            "p75_compensation": round(row[5], 2),
                            "avg_compensation": round(row[6], 2),
                        }
                    )

                analysis_desc = lookback_description or "All employees"
                if annualized and "annualized" not in analysis_desc.lower():
                    analysis_desc += (
                        " (compensation annualized for partial-year employees)"
                    )

                return {
                    "total_employees": total_count,
                    "recent_hires_only": recent_hires_only,
                    "lookback_years": lookback_years if recent_hires_only else None,
                    "has_level_data": True,
                    "analysis_type": analysis_desc,
                    "compensation_annualized": annualized,
                    "levels": levels,
                    "source_file": Path(file_path).name,
                }
            else:
                # No level data - provide overall distribution with suggested bands
                overall_stats = conn.execute("""
                    SELECT
                        MIN(_compensation) as min_comp,
                        MAX(_compensation) as max_comp,
                        MEDIAN(_compensation) as median_comp,
                        QUANTILE_CONT(_compensation, 0.05) as p5_comp,
                        QUANTILE_CONT(_compensation, 0.10) as p10_comp,
                        QUANTILE_CONT(_compensation, 0.25) as p25_comp,
                        QUANTILE_CONT(_compensation, 0.50) as p50_comp,
                        QUANTILE_CONT(_compensation, 0.75) as p75_comp,
                        QUANTILE_CONT(_compensation, 0.90) as p90_comp,
                        QUANTILE_CONT(_compensation, 0.95) as p95_comp,
                        QUANTILE_CONT(_compensation, 0.97) as p97_comp,
                        AVG(_compensation) as avg_comp
                    FROM census
                """).fetchone()
                assert overall_stats is not None, "Expected a row from aggregate query"

                # Create suggested level ranges based on percentiles
                suggested_levels = [
                    {
                        "level": 1,
                        "name": "Staff",
                        "suggested_min": round(overall_stats[3], 0),  # p5
                        "suggested_max": round(overall_stats[5], 0),  # p25
                        "percentile_range": "5th-25th",
                    },
                    {
                        "level": 2,
                        "name": "Manager",
                        "suggested_min": round(overall_stats[5], 0),  # p25
                        "suggested_max": round(overall_stats[6], 0),  # p50
                        "percentile_range": "25th-50th",
                    },
                    {
                        "level": 3,
                        "name": "Sr Manager",
                        "suggested_min": round(overall_stats[6], 0),  # p50
                        "suggested_max": round(overall_stats[7], 0),  # p75
                        "percentile_range": "50th-75th",
                    },
                    {
                        "level": 4,
                        "name": "Director",
                        "suggested_min": round(overall_stats[7], 0),  # p75
                        "suggested_max": round(overall_stats[8], 0),  # p90
                        "percentile_range": "75th-90th",
                    },
                    {
                        "level": 5,
                        "name": "VP",
                        "suggested_min": round(overall_stats[8], 0),  # p90
                        "suggested_max": round(overall_stats[10], 0),  # p97
                        "percentile_range": "90th-97th",
                    },
                ]

                analysis_desc = lookback_description or "All employees"
                if annualized and "annualized" not in analysis_desc.lower():
                    analysis_desc += (
                        " (compensation annualized for partial-year employees)"
                    )

                return {
                    "total_employees": total_count,
                    "recent_hires_only": recent_hires_only,
                    "lookback_years": lookback_years if recent_hires_only else None,
                    "has_level_data": False,
                    "analysis_type": analysis_desc,
                    "compensation_annualized": annualized,
                    "message": (
                        "Census does not have job level data. Showing overall compensation distribution with suggested level ranges based on percentiles of recent hires."
                        if recent_hires_only
                        else "Census does not have job level data. Showing overall compensation distribution with suggested level ranges based on percentiles."
                    ),
                    "overall_stats": {
                        "min_compensation": round(overall_stats[0], 2),
                        "max_compensation": round(overall_stats[1], 2),
                        "median_compensation": round(overall_stats[2], 2),
                        "p10_compensation": round(overall_stats[4], 2),
                        "p25_compensation": round(overall_stats[5], 2),
                        "p75_compensation": round(overall_stats[7], 2),
                        "p90_compensation": round(overall_stats[8], 2),
                        "avg_compensation": round(overall_stats[11], 2),
                    },
                    "suggested_levels": suggested_levels,
                    "source_file": Path(file_path).name,
                }
        finally:
            conn.close()
