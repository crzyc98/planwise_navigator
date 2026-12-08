"""Tests for census file field validation warnings.

Tests structured warning generation with severity tiers, impact descriptions,
alias detection, and backward compatibility of flat validation_warnings.
"""

import csv
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from planalign_api.models.imports import FieldMapping
from planalign_api.services.file_service import FileService
from planalign_api.services.mapping_engine import MappingEngine


@pytest.fixture
def tmp_workspace(tmp_path):
    """Create a temporary workspace directory structure."""
    workspace_id = "test-workspace"
    workspace_dir = tmp_path / workspace_id
    workspace_dir.mkdir()
    (workspace_dir / "data").mkdir()
    return tmp_path, workspace_id


@pytest.fixture
def file_service(tmp_workspace):
    """Create a FileService instance with the temp workspace root."""
    workspaces_root, _ = tmp_workspace
    return FileService(workspaces_root)


def _create_csv(
    workspace_root: Path, workspace_id: str, filename: str, columns: list, rows: list
) -> bytes:
    """Helper to create a CSV file and return its bytes."""
    data_dir = workspace_root / workspace_id / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    file_path = data_dir / filename
    with open(file_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(columns)
        for row in rows:
            writer.writerow(row)
    return file_path.read_bytes()


class TestBooleanNormalization:
    """Boolean-like census inputs are canonicalized at the upload boundary."""

    # #1250: "t"/"f" codes are accepted both ways, not only on the "t" rows
    @pytest.mark.parametrize(("yes", "no"), [(1, 0), ("t", "f"), ("T", "F")])
    def test_integer_active_values_are_saved_as_boolean(
        self, file_service, tmp_workspace, yes, no
    ):
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "integer-active.csv",
            columns=["employee_id", "active"],
            rows=[["EMP001", yes], ["EMP002", no], ["EMP003", ""]],
        )

        _, _, absolute_path = file_service.save_uploaded_file(
            workspace_id, content, "integer-active.csv"
        )

        conn = duckdb.connect(":memory:")
        try:
            schema_rows = conn.execute(
                "DESCRIBE SELECT * FROM read_parquet(?)", [absolute_path]
            ).fetchall()
            column_type = next(row[1] for row in schema_rows if row[0] == "active")
            values = conn.execute(
                "SELECT active FROM read_parquet(?) ORDER BY employee_id",
                [absolute_path],
            ).fetchall()
        finally:
            conn.close()
        assert column_type == "BOOLEAN"
        assert values == [(True,), (False,), (None,)]

    def test_unsupported_active_value_is_rejected_before_save(
        self, file_service, tmp_workspace
    ):
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "invalid-active.csv",
            columns=["employee_id", "active"],
            rows=[["EMP001", "sometimes"]],
        )

        with pytest.raises(ValueError, match="unsupported boolean value") as exc_info:
            file_service.save_uploaded_file(workspace_id, content, "invalid-active.csv")

        assert "'active'" in str(exc_info.value)
        assert "row 1" in str(exc_info.value)
        assert "sometimes" not in str(exc_info.value)
        assert not (workspace_root / workspace_id / "data" / "census.parquet").exists()


class TestCanonicalTypeNormalization:
    """Date and numeric inputs are validated and saved with canonical types."""

    def test_dates_and_currency_values_are_normalized(
        self, file_service, tmp_workspace
    ):
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "formatted-values.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
            ],
            rows=[["EMP001", "01/15/2020", "$75,000.50"]],
        )

        _, _, absolute_path = file_service.save_uploaded_file(
            workspace_id, content, "formatted-values.csv"
        )

        conn = duckdb.connect(":memory:")
        try:
            schema = {
                row[0]: row[1]
                for row in conn.execute(
                    "DESCRIBE SELECT * FROM read_parquet(?)", [absolute_path]
                ).fetchall()
            }
            row = conn.execute(
                "SELECT employee_hire_date, employee_gross_compensation "
                "FROM read_parquet(?)",
                [absolute_path],
            ).fetchone()
        finally:
            conn.close()
        assert schema["employee_hire_date"] == "DATE"
        assert schema["employee_gross_compensation"] == "DOUBLE"
        assert str(row[0]) == "2020-01-15"
        assert row[1] == 75000.5

    def test_unparseable_numeric_value_is_rejected(self, file_service, tmp_workspace):
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "invalid-number.csv",
            columns=["employee_id", "employee_gross_compensation"],
            rows=[["EMP001", "competitive"]],
        )

        with pytest.raises(
            ValueError, match="cannot be parsed as a number"
        ) as exc_info:
            file_service.save_uploaded_file(workspace_id, content, "invalid-number.csv")

        assert "'employee_gross_compensation'" in str(exc_info.value)
        assert "row 1" in str(exc_info.value)
        assert "competitive" not in str(exc_info.value)

    @pytest.mark.parametrize("sql_type", ["DATE", "TIMESTAMP", "TIMESTAMPTZ"])
    def test_native_parquet_dates_are_accepted(
        self, file_service, tmp_workspace, sql_type
    ):
        _, workspace_id = tmp_workspace
        with duckdb.connect(":memory:") as conn:
            content_path = tmp_workspace[0] / workspace_id / "data" / "native.parquet"
            conn.execute(
                f"COPY (SELECT 'E1' AS employee_id, "
                f"CAST('1980-01-02' AS {sql_type}) AS employee_birth_date) "
                f"TO '{content_path}' (FORMAT PARQUET)"
            )
        _, _, output = file_service.save_uploaded_file(
            workspace_id, content_path.read_bytes(), "native.parquet"
        )
        with duckdb.connect(":memory:") as conn:
            assert (
                conn.execute(
                    "SELECT employee_birth_date FROM read_parquet(?)", [output]
                )
                .fetchone()[0]
                .isoformat()
                == "1980-01-02"
            )

    @pytest.mark.parametrize(
        "raw,expected",
        [("1,234.56", 1234.56), ("$12,345", 12345.0), ("(1,250.25)", -1250.25)],
    )
    def test_valid_grouped_numbers(self, file_service, tmp_workspace, raw, expected):
        root, workspace_id = tmp_workspace
        content = _create_csv(
            root,
            workspace_id,
            "number.csv",
            ["employee_id", "employee_gross_compensation"],
            [["E1", raw]],
        )
        _, _, output = file_service.save_uploaded_file(
            workspace_id, content, "number.csv"
        )
        with duckdb.connect(":memory:") as conn:
            assert (
                conn.execute(
                    "SELECT employee_gross_compensation FROM read_parquet(?)", [output]
                ).fetchone()[0]
                == expected
            )
        mapped = MappingEngine().apply(
            pd.DataFrame({"salary": [raw]}),
            [
                FieldMapping(
                    input_column="salary",
                    output_column="employee_gross_compensation",
                    output_type="decimal",
                )
            ],
        )
        assert mapped["employee_gross_compensation"].iloc[0] == expected

    @pytest.mark.parametrize("raw", ["1.234,56", "12,5", "12,345,67"])
    def test_invalid_grouped_numbers(self, file_service, tmp_workspace, raw):
        root, workspace_id = tmp_workspace
        content = _create_csv(
            root,
            workspace_id,
            "number.csv",
            ["employee_id", "employee_gross_compensation"],
            [["E1", raw]],
        )
        with pytest.raises(ValueError, match="cannot be parsed as a number"):
            file_service.save_uploaded_file(workspace_id, content, "number.csv")
        with pytest.raises(ValueError, match="cannot be parsed as a number"):
            MappingEngine().apply(
                pd.DataFrame({"salary": [raw]}),
                [
                    FieldMapping(
                        input_column="salary",
                        output_column="employee_gross_compensation",
                        output_type="decimal",
                    )
                ],
            )

    def test_one_date_order_per_column(self, file_service, tmp_workspace):
        root, workspace_id = tmp_workspace
        content = _create_csv(
            root,
            workspace_id,
            "dates.csv",
            ["employee_id", "employee_hire_date"],
            [["E1", "03/04/2020"], ["E2", "25/04/2020"]],
        )
        _, _, output = file_service.save_uploaded_file(
            workspace_id, content, "dates.csv"
        )
        with duckdb.connect(":memory:") as conn:
            assert conn.execute(
                "SELECT employee_hire_date FROM read_parquet(?) ORDER BY employee_id",
                [output],
            ).fetchall() == [(date(2020, 4, 3),), (date(2020, 4, 25),)]

    def test_ambiguous_date_waits_for_one_selected_order(
        self, file_service, tmp_workspace
    ):
        root, workspace_id = tmp_workspace
        content = _create_csv(
            root,
            workspace_id,
            "ambiguous.csv",
            ["employee_id", "employee_hire_date"],
            [["E1", "03/04/2020"], ["E2", "05/06/2020"]],
        )
        with pytest.raises(ValueError, match="ambiguous dates"):
            file_service.save_uploaded_file(workspace_id, content, "ambiguous.csv")

        _, _, output = file_service.save_uploaded_file(
            workspace_id,
            content,
            "ambiguous.csv",
            date_formats={"employee_hire_date": "%d/%m/%Y"},
        )
        with duckdb.connect(":memory:") as conn:
            assert conn.execute(
                "SELECT employee_hire_date FROM read_parquet(?) ORDER BY employee_id",
                [output],
            ).fetchall() == [(date(2020, 4, 3),), (date(2020, 6, 5),)]


# =============================================================================
# Phase 2 (US1): Critical field warning tests
# =============================================================================


class TestCriticalFieldWarnings:
    """Test structured warnings for missing critical fields."""

    def test_missing_single_critical_field_returns_structured_warning(
        self, file_service, tmp_workspace
    ):
        """Missing employee_birth_date should produce a critical structured warning."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_termination_date",
                "active",
            ],
            rows=[["EMP001", "2020-01-15", "75000", "2025-01-01", "true"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        critical = [w for w in structured if w["severity"] == "critical"]
        assert len(critical) == 1
        assert critical[0]["field_name"] == "employee_birth_date"
        assert critical[0]["warning_type"] == "missing"
        assert critical[0]["severity"] == "critical"
        assert len(critical[0]["impact_description"]) > 0

    def test_missing_multiple_critical_fields_returns_one_warning_per_field(
        self, file_service, tmp_workspace
    ):
        """Each missing critical field should have its own structured warning."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=["employee_id", "active"],
            rows=[["EMP001", "true"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        critical = [w for w in structured if w["severity"] == "critical"]
        critical_names = {w["field_name"] for w in critical}
        assert "employee_hire_date" in critical_names
        assert "employee_gross_compensation" in critical_names
        assert "employee_birth_date" in critical_names
        assert len(critical) == 3

    def test_all_critical_fields_present_returns_no_critical_warnings(
        self, file_service, tmp_workspace
    ):
        """No critical warnings when all critical columns are present."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "2025-01-01", "true"]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        critical = [w for w in structured if w["severity"] == "critical"]
        assert len(critical) == 0

    def test_flat_validation_warnings_still_populated(
        self, file_service, tmp_workspace
    ):
        """Backward compat: validation_warnings List[str] must still be populated."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=["employee_id"],
            rows=[["EMP001"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        flat_warnings = metadata.get("validation_warnings", [])
        assert len(flat_warnings) > 0
        assert all(isinstance(w, str) for w in flat_warnings)

    def test_critical_warning_has_impact_description(self, file_service, tmp_workspace):
        """Each critical warning must have a non-empty impact_description."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=["employee_id"],
            rows=[["EMP001"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        critical = [w for w in structured if w["severity"] == "critical"]
        for warning in critical:
            assert warning[
                "impact_description"
            ], f"Missing impact for {warning['field_name']}"
            assert warning[
                "suggested_action"
            ], f"Missing action for {warning['field_name']}"


# =============================================================================
# Phase 3 (US2): Optional field warning tests
# =============================================================================


class TestOptionalFieldWarnings:
    """Test structured warnings for missing optional fields."""

    def test_missing_optional_field_returns_optional_warning(
        self, file_service, tmp_workspace
    ):
        """Missing employee_termination_date should produce an optional structured warning."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "active",
            ],
            rows=[["EMP001", "2020-01-15", "75000", "1985-06-01", "true"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        optional = [w for w in structured if w["severity"] == "optional"]
        optional_names = {w["field_name"] for w in optional}
        assert "employee_termination_date" in optional_names

    def test_all_optional_fields_present_returns_no_optional_warnings(
        self, file_service, tmp_workspace
    ):
        """No optional warnings when all optional columns are present."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "2025-01-01", "true"]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        optional = [w for w in structured if w["severity"] == "optional"]
        assert len(optional) == 0

    def test_mixed_critical_and_optional_warnings(self, file_service, tmp_workspace):
        """Both critical and optional warnings returned when both tiers missing."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
            ],
            rows=[["EMP001", "2020-01-15", "75000"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        critical = [w for w in structured if w["severity"] == "critical"]
        optional = [w for w in structured if w["severity"] == "optional"]
        assert len(critical) >= 1  # at least employee_birth_date
        assert len(optional) >= 1  # at least employee_termination_date or active


# =============================================================================
# Phase 4 (US3): Alias detection tests
# =============================================================================


class TestAliasDetection:
    """Test structured warnings for detected column aliases."""

    def test_alias_found_generates_auto_mapped_warning(
        self, file_service, tmp_workspace
    ):
        """Alias column is auto-renamed and produces warning_type='auto_mapped'."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "2025-01-01", "true"]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        auto_mapped = [w for w in structured if w["warning_type"] == "auto_mapped"]
        assert len(auto_mapped) == 1
        assert auto_mapped[0]["field_name"] == "employee_hire_date"
        assert auto_mapped[0]["detected_alias"] == "hire_date"
        assert auto_mapped[0]["severity"] == "info"

        # Verify the saved file has canonical column names
        assert "employee_hire_date" in metadata["columns"]
        assert "hire_date" not in metadata["columns"]

    def test_alias_replaces_generic_missing_warning(self, file_service, tmp_workspace):
        """When alias is auto-mapped, no generic 'missing' warning for same field."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "2025-01-01", "true"]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        hire_date_warnings = [
            w for w in structured if w["field_name"] == "employee_hire_date"
        ]
        assert len(hire_date_warnings) == 1
        assert hire_date_warnings[0]["warning_type"] == "auto_mapped"

    def test_alias_when_target_column_also_present(self, file_service, tmp_workspace):
        """No alias warning when both the alias and the canonical column exist."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "hire_date",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                [
                    "EMP001",
                    "2020-01-15",
                    "2020-01-15",
                    "75000",
                    "1985-06-01",
                    "2025-01-01",
                    "true",
                ]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        hire_date_warnings = [
            w for w in structured if w["field_name"] == "employee_hire_date"
        ]
        assert len(hire_date_warnings) == 0


# =============================================================================
# Phase 5: Edge case tests
# =============================================================================


class TestEdgeCases:
    """Test edge cases for field validation warnings."""

    def test_only_employee_id_shows_all_critical_missing(
        self, file_service, tmp_workspace
    ):
        """File with only employee_id should list all critical fields as missing."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=["employee_id"],
            rows=[["EMP001"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        structured = metadata.get("structured_warnings", [])
        critical = [w for w in structured if w["severity"] == "critical"]
        critical_names = {w["field_name"] for w in critical}
        assert "employee_hire_date" in critical_names
        assert "employee_gross_compensation" in critical_names
        assert "employee_birth_date" in critical_names

    def test_structured_warnings_coexist_with_flat_warnings(
        self, file_service, tmp_workspace
    ):
        """Both structured_warnings and validation_warnings populated together."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=["employee_id"],
            rows=[["EMP001"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        assert len(metadata["validation_warnings"]) > 0
        assert len(metadata["structured_warnings"]) > 0

    def test_no_warnings_when_all_fields_present(self, file_service, tmp_workspace):
        """No warnings of any kind when all expected fields are present."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "2025-01-01", "true"]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        assert len(metadata["validation_warnings"]) == 0
        assert len(metadata["structured_warnings"]) == 0


# =============================================================================
# Phase 6: Data Quality - Null/Empty checks
# =============================================================================


class TestDataQualityNullEmpty:
    """Test row-level null/empty data quality checks."""

    def test_null_employee_id_is_rejected(self, file_service, tmp_workspace):
        """A census row without an employee ID must not be persisted."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["", "2020-01-15", "75000", "1985-06-01", "", "true"],
                ["EMP002", "2021-03-01", "80000", "1990-02-15", "", "true"],
            ],
        )

        with pytest.raises(ValueError, match="1 blank or null employee ID"):
            file_service.save_uploaded_file(workspace_id, content, "test.csv")

    def test_null_optional_field_produces_warning_severity(
        self, file_service, tmp_workspace
    ):
        """Null optional field should produce warning-severity DQ warning."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "", "true"],
                ["EMP002", "2021-03-01", "80000", "1990-02-15", "", "true"],
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        dq = metadata.get("data_quality_warnings", [])
        null_term = [
            w
            for w in dq
            if w["field_name"] == "employee_termination_date"
            and w["check_type"] == "null_or_empty"
        ]
        assert len(null_term) == 1
        assert null_term[0]["severity"] == "warning"

    def test_clean_data_produces_no_dq_warnings(self, file_service, tmp_workspace):
        """Fully populated data should produce no DQ warnings."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "2025-01-01", "true"],
                ["EMP002", "2021-03-01", "80000", "1990-02-15", "2025-06-01", "true"],
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        dq = metadata.get("data_quality_warnings", [])
        assert len(dq) == 0

    def test_blank_employee_id_error_reports_all_affected_rows(
        self, file_service, tmp_workspace
    ):
        """The blocking error should report the total affected row count."""
        workspace_root, workspace_id = tmp_workspace
        rows = [
            ["", "2020-01-15", "75000", "1985-06-01", "", "true"] for _ in range(10)
        ]
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=rows,
        )

        with pytest.raises(ValueError, match="10 blank or null employee ID"):
            file_service.save_uploaded_file(workspace_id, content, "test.csv")

    def test_blank_employee_id_does_not_replace_existing_census(
        self, file_service, tmp_workspace
    ):
        """A rejected upload must leave the prior canonical census intact."""
        workspace_root, workspace_id = tmp_workspace
        valid_content = _create_csv(
            workspace_root,
            workspace_id,
            "valid.csv",
            columns=["employee_id"],
            rows=[["EMP001"]],
        )
        _, _, existing_path = file_service.save_uploaded_file(
            workspace_id, valid_content, "valid.csv"
        )
        original_bytes = Path(existing_path).read_bytes()
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["", "2020-01-15", "75000", "1985-06-01", "", "true"],
            ],
        )

        with pytest.raises(ValueError, match="blank or null employee ID"):
            file_service.save_uploaded_file(workspace_id, content, "test.csv")

        assert Path(existing_path).read_bytes() == original_bytes


# =============================================================================
# Phase 7: Data Quality - Date checks
# =============================================================================


class TestDataQualityDates:
    """Test row-level date quality checks."""

    def test_unparseable_dates_flagged(self, file_service, tmp_workspace):
        """Unparseable date strings should be rejected before persistence."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "not-a-date", "75000", "1985-06-01", "", "true"],
                ["EMP002", "2021-03-01", "80000", "1990-02-15", "", "true"],
            ],
        )

        with pytest.raises(ValueError, match="cannot be parsed as a date") as exc_info:
            file_service.save_uploaded_file(workspace_id, content, "test.csv")

        assert "'employee_hire_date'" in str(exc_info.value)
        assert "row 1" in str(exc_info.value)
        assert "not-a-date" not in str(exc_info.value)


# =============================================================================
# Phase 8: Data Quality - Numeric checks
# =============================================================================


class TestDataQualityNumeric:
    """Test row-level numeric quality checks."""

    def test_negative_compensation_flagged(self, file_service, tmp_workspace):
        """Negative compensation values should produce a DQ warning."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "-5000", "1985-06-01", "", "true"],
                ["EMP002", "2021-03-01", "80000", "1990-02-15", "", "true"],
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        dq = metadata.get("data_quality_warnings", [])
        neg_comp = [
            w
            for w in dq
            if w["field_name"] == "employee_gross_compensation"
            and w["check_type"] == "negative_value"
        ]
        assert len(neg_comp) == 1
        assert neg_comp[0]["severity"] == "warning"
        assert neg_comp[0]["affected_count"] == 1

    def test_zero_compensation_flagged(self, file_service, tmp_workspace):
        """Zero compensation should also be flagged."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "0", "1985-06-01", "", "true"],
                ["EMP002", "2021-03-01", "80000", "1990-02-15", "", "true"],
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        dq = metadata.get("data_quality_warnings", [])
        neg_comp = [
            w
            for w in dq
            if w["field_name"] == "employee_gross_compensation"
            and w["check_type"] == "negative_value"
        ]
        assert len(neg_comp) == 1


# =============================================================================
# Phase 9: Data Quality - Backward compatibility
# =============================================================================


class TestDataQualitySamples:
    def test_samples_give_row_numbers_without_cell_values(
        self, file_service, tmp_workspace
    ):
        """A warning says which rows to fix; it does not repeat their values (#1357)."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "-5000", "1985-06-01", "", "true"],
                ["EMP002", "2021-03-01", "80000", "1990-02-15", "", "true"],
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        samples = [
            sample
            for warning in metadata["data_quality_warnings"]
            for sample in warning["samples"]
        ]
        assert samples
        assert all(set(sample) == {"row_number"} for sample in samples)
        assert "-5000" not in str(metadata["data_quality_warnings"])


class TestDataQualityBackwardCompat:
    """Test backward compatibility of data_quality_warnings field."""

    def test_data_quality_warnings_field_always_present(
        self, file_service, tmp_workspace
    ):
        """data_quality_warnings should always be present in metadata."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "2025-01-01", "true"]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        assert "data_quality_warnings" in metadata
        assert isinstance(metadata["data_quality_warnings"], list)

    def test_structured_warnings_unaffected_by_dq(self, file_service, tmp_workspace):
        """Existing structured_warnings should be unaffected by DQ additions."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=["employee_id"],
            rows=[["EMP001"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        # structured_warnings should still have the missing-field warnings
        assert len(metadata["structured_warnings"]) > 0
        # data_quality_warnings is separate
        assert "data_quality_warnings" in metadata

    def test_validate_path_includes_dq_warnings(self, file_service, tmp_workspace):
        """validate_path should also include data_quality_warnings."""
        workspace_root, workspace_id = tmp_workspace
        _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["", "2020-01-15", "75000", "1985-06-01", "", "true"],
            ],
        )

        result = file_service.validate_path(workspace_id, "data/test.csv")

        assert result["valid"] is True
        assert "data_quality_warnings" in result
        assert isinstance(result["data_quality_warnings"], list)
        # Should have null employee_id warning
        null_id = [
            w
            for w in result["data_quality_warnings"]
            if w["field_name"] == "employee_id" and w["check_type"] == "null_or_empty"
        ]
        assert len(null_id) == 1


# =============================================================================
# Column Auto-Mapping Tests
# =============================================================================


class TestColumnAutoMapping:
    """Test automatic column renaming from aliases to canonical names."""

    def test_alias_columns_are_renamed(self, file_service, tmp_workspace):
        """Alias columns should be renamed to canonical names in the saved file."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "hire_date",
                "compensation",
                "birth_date",
                "active",
            ],
            rows=[["EMP001", "2020-01-15", "75000", "1985-06-01", "true"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        # Canonical names should be in the saved columns
        assert "employee_hire_date" in metadata["columns"]
        assert "employee_gross_compensation" in metadata["columns"]
        assert "employee_birth_date" in metadata["columns"]
        # Original aliases should NOT be in the saved columns
        assert "hire_date" not in metadata["columns"]
        assert "compensation" not in metadata["columns"]
        assert "birth_date" not in metadata["columns"]

    def test_canonical_columns_untouched(self, file_service, tmp_workspace):
        """Columns already using canonical names should not be affected."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "2025-01-01", "true"]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        assert "employee_hire_date" in metadata["columns"]
        assert len(metadata["column_renames"]) == 0

    def test_both_alias_and_canonical_skips_rename(self, file_service, tmp_workspace):
        """When both alias and canonical column exist, skip rename for that column."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "hire_date",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "employee_termination_date",
                "active",
            ],
            rows=[
                [
                    "EMP001",
                    "2020-01-15",
                    "2020-01-15",
                    "75000",
                    "1985-06-01",
                    "2025-01-01",
                    "true",
                ]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        # Both columns should still exist (no rename attempted)
        assert "employee_hire_date" in metadata["columns"]
        assert "hire_date" in metadata["columns"]
        # No rename for hire_date
        hire_renames = [
            r for r in metadata["column_renames"] if r["original"] == "hire_date"
        ]
        assert len(hire_renames) == 0

    def test_unknown_columns_preserved(self, file_service, tmp_workspace):
        """Unknown/custom columns should pass through unchanged."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "custom_field",
                "department_code",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "foo", "DEPT1", "true"]
            ],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        assert "custom_field" in metadata["columns"]
        assert "department_code" in metadata["columns"]

    def test_column_renames_populated_in_metadata(self, file_service, tmp_workspace):
        """column_renames should list each rename performed."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=["employee_id", "hire_date", "salary", "dob", "active"],
            rows=[["EMP001", "2020-01-15", "75000", "1985-06-01", "true"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        renames = metadata["column_renames"]
        rename_map = {r["original"]: r["canonical"] for r in renames}
        assert rename_map["hire_date"] == "employee_hire_date"
        assert rename_map["salary"] == "employee_gross_compensation"
        assert rename_map["dob"] == "employee_birth_date"

    def test_csv_converted_to_parquet(self, file_service, tmp_workspace):
        """CSV files should be converted to parquet format."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "active",
            ],
            rows=[["EMP001", "2020-01-15", "75000", "1985-06-01", "true"]],
        )

        relative_path, metadata, absolute_path = file_service.save_uploaded_file(
            workspace_id, content, "test.csv"
        )

        assert relative_path == "data/census.parquet"
        assert absolute_path.endswith("census.parquet")
        assert Path(absolute_path).exists()


# =============================================================================
# Filename Normalization Tests
# =============================================================================


class TestFilenameNormalization:
    """Test that uploaded files are always saved as census.parquet."""

    def test_file_saved_as_census_parquet(self, file_service, tmp_workspace):
        """Regardless of input filename, output should be census.parquet."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "my_custom_census_2024.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "active",
            ],
            rows=[["EMP001", "2020-01-15", "75000", "1985-06-01", "true"]],
        )

        relative_path, _, absolute_path = file_service.save_uploaded_file(
            workspace_id, content, "my_custom_census_2024.csv"
        )

        assert relative_path == "data/census.parquet"
        assert Path(absolute_path).name == "census.parquet"

    def test_original_filename_preserved_in_metadata(self, file_service, tmp_workspace):
        """Original filename should be stored in metadata."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "hr_export_jan2025.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "active",
            ],
            rows=[["EMP001", "2020-01-15", "75000", "1985-06-01", "true"]],
        )

        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content, "hr_export_jan2025.csv"
        )

        assert metadata["original_filename"] == "hr_export_jan2025.csv"

    def test_temp_files_cleaned_up(self, file_service, tmp_workspace):
        """Temp files should be cleaned up after normalization."""
        workspace_root, workspace_id = tmp_workspace
        content = _create_csv(
            workspace_root,
            workspace_id,
            "test.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "active",
            ],
            rows=[["EMP001", "2020-01-15", "75000", "1985-06-01", "true"]],
        )

        file_service.save_uploaded_file(workspace_id, content, "test.csv")

        data_dir = workspace_root / workspace_id / "data"
        temp_files = list(data_dir.glob("_temp_upload*"))
        assert len(temp_files) == 0

    def test_multiple_uploads_overwrite_census_parquet(
        self, file_service, tmp_workspace
    ):
        """Later uploads should overwrite census.parquet."""
        workspace_root, workspace_id = tmp_workspace

        # First upload
        content1 = _create_csv(
            workspace_root,
            workspace_id,
            "first.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "active",
            ],
            rows=[["EMP001", "2020-01-15", "75000", "1985-06-01", "true"]],
        )
        file_service.save_uploaded_file(workspace_id, content1, "first.csv")

        # Second upload
        content2 = _create_csv(
            workspace_root,
            workspace_id,
            "second.csv",
            columns=[
                "employee_id",
                "employee_hire_date",
                "employee_gross_compensation",
                "employee_birth_date",
                "active",
            ],
            rows=[
                ["EMP001", "2020-01-15", "75000", "1985-06-01", "true"],
                ["EMP002", "2021-03-01", "80000", "1990-02-15", "true"],
            ],
        )
        _, metadata, _ = file_service.save_uploaded_file(
            workspace_id, content2, "second.csv"
        )

        # Should have 2 rows from second upload
        assert metadata["row_count"] == 2
        assert metadata["original_filename"] == "second.csv"


@pytest.mark.fast
class TestCensusFilePathContainmentOrder:
    """Census path endpoints check workspaces_root containment before filesystem checks."""

    _ENDPOINTS = [
        ("validate-path", {}),
        ("set-census-path", {}),
        ("analyze-age-distribution", {}),
        ("analyze-part-time-pct", {}),
        ("analyze-minimum-wage", {"steps": []}),
        ("analyze-compensation-by-level", {"lookback_years": 4}),
    ]

    @staticmethod
    def _seed_workspace_with_census(client, tmp_path: Path) -> tuple[str, Path]:
        ws_resp = client.post("/api/workspaces", json={"name": "Containment WS"})
        assert ws_resp.status_code == 201
        workspace_id = ws_resp.json()["id"]
        data_dir = tmp_path / "workspaces" / workspace_id / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        census_path = data_dir / "census.csv"
        census_path.write_text(
            "employee_id,employee_birth_date,employee_hire_date,"
            "employee_gross_compensation,scheduled_hours_per_week,active\n"
            "E001,1985-04-10,2020-01-15,75000,40,true\n"
            "E002,1990-08-20,2021-06-01,85000,15,true\n",
            encoding="utf-8",
        )
        return workspace_id, census_path

    @pytest.mark.parametrize(("endpoint", "extra_payload"), _ENDPOINTS)
    def test_outside_paths_return_identical_response_regardless_of_existence(
        self,
        client_factory,
        tmp_path: Path,
        endpoint: str,
        extra_payload: dict,
    ) -> None:
        client = client_factory(None)
        workspace_id, _ = self._seed_workspace_with_census(client, tmp_path)

        outside_file = tmp_path / "outside_existing.csv"
        outside_file.write_text("employee_id\nE1\n", encoding="utf-8")
        outside_txt = tmp_path / "outside_notes.txt"
        outside_txt.write_text("plain text", encoding="utf-8")
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        outside_missing = tmp_path / "outside_missing.csv"

        link_escape = (
            tmp_path / "workspaces" / workspace_id / "data" / "escape_link.csv"
        )
        link_escape.symlink_to(outside_file)

        outside_cases = [
            str(outside_file),
            str(outside_txt),
            str(outside_dir),
            str(outside_missing),
            "../../outside_existing.csv",
            "data/escape_link.csv",
        ]

        url = f"/api/workspaces/{workspace_id}/{endpoint}"
        responses = [
            client.post(url, json={"file_path": candidate, **extra_payload})
            for candidate in outside_cases
        ]

        first = responses[0]
        assert first.status_code == 400
        assert first.json() == {"detail": "Invalid census file path"}
        for resp in responses:
            assert resp.status_code == first.status_code
            assert resp.json() == first.json()
            assert str(tmp_path) not in resp.text

    @pytest.mark.parametrize(("endpoint", "extra_payload"), _ENDPOINTS)
    def test_inside_root_relative_and_absolute_paths_still_work(
        self,
        client_factory,
        tmp_path: Path,
        endpoint: str,
        extra_payload: dict,
    ) -> None:
        client = client_factory(None)
        workspace_id, census_path = self._seed_workspace_with_census(client, tmp_path)
        url = f"/api/workspaces/{workspace_id}/{endpoint}"

        for valid_path in ("data/census.csv", str(census_path.resolve())):
            resp = client.post(url, json={"file_path": valid_path, **extra_payload})
            assert resp.status_code == 200, (endpoint, valid_path, resp.text)

        missing_resp = client.post(
            url, json={"file_path": "data/does_not_exist.csv", **extra_payload}
        )
        if endpoint == "validate-path":
            assert missing_resp.status_code == 200
            body = missing_resp.json()
            assert body["valid"] is False
            assert body["exists"] is False
            assert "File not found" in body["error_message"]
        else:
            assert missing_resp.status_code == 422
            assert "File not found" in missing_resp.json()["detail"]
