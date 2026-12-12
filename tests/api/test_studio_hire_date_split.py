"""Studio hire-date split census preview (#1428).

All census fixtures are small synthetic files built inside ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

import duckdb
import pytest

from planalign_api.services.file_service import FileService

pytestmark = [pytest.mark.fast]

STARTING = "Employees the run starts with (active, no termination date)"
EVERYONE = "All census employees (no active or termination date column)"

_EXPECTED_RESPONSE_KEYS = {
    "cutoff_date",
    "population",
    "pay_column",
    "total_headcount",
    "total_pay",
    "hired_before",
    "hired_on_or_after",
    "missing_hire_date",
    "census_rows_missing_hire_date",
}


def _sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return repr(value)


def _write_parquet(
    target: Path, columns: Sequence[str], rows: Sequence[Sequence[Any]]
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    col_list = ", ".join(columns)
    values = ", ".join(
        "(" + ", ".join(_sql_literal(v) for v in row) + ")" for row in rows
    )
    with duckdb.connect() as conn:
        conn.execute(
            f"COPY (SELECT * FROM (VALUES {values}) t({col_list})) "
            f"TO '{target}' (FORMAT PARQUET)"
        )


def _write_csv(
    target: Path, columns: Sequence[str], rows: Sequence[Sequence[Any]]
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [",".join(columns)]
    for row in rows:
        lines.append(",".join("" if v is None else str(v) for v in row))
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_split_partitions_headcount_pay_and_shares_inclusively(tmp_path: Path) -> None:
    cols = (
        "employee_id",
        "active",
        "employee_hire_date",
        "employee_gross_compensation",
    )
    rows = [
        ("E1", True, "2012-12-31", 100_000.0),  # strictly before
        ("E2", True, "2013-01-01", 60_000.0),  # exact boundary -> on or after
        ("E3", True, "2019-06-15", 20_000.0),  # strictly after
        ("E4", True, None, 20_000.0),  # missing hire date
        ("E5", True, "not-a-date", 0.0),  # unparseable -> missing hire date
        ("E6", False, "2010-01-01", 999_999.0),  # inactive -> excluded
    ]
    _write_parquet(tmp_path / "ws" / "data" / "census.parquet", cols, rows)

    result = FileService(tmp_path).analyze_hire_date_split(
        "ws", "data/census.parquet", "2013-01-01"
    )

    assert set(result) == _EXPECTED_RESPONSE_KEYS
    assert result["cutoff_date"] == "2013-01-01"
    assert result["population"] == STARTING
    assert result["pay_column"] == "employee_gross_compensation"
    assert result["total_headcount"] == 5
    assert result["total_pay"] == pytest.approx(200_000.0)
    assert result["hired_before"] == {
        "headcount": 1,
        "pay": pytest.approx(100_000.0),
        "pay_share": pytest.approx(0.5),
    }
    assert result["hired_on_or_after"] == {
        "headcount": 2,
        "pay": pytest.approx(80_000.0),
        "pay_share": pytest.approx(0.4),
    }
    assert result["missing_hire_date"] == {
        "headcount": 2,
        "pay": pytest.approx(20_000.0),
        "pay_share": pytest.approx(0.1),
    }


def test_deduplication_matches_stg_census_data(tmp_path: Path) -> None:
    """Most recent hire date wins (pay breaks ties) before active filtering."""
    cols = (
        "employee_id",
        "active",
        "employee_hire_date",
        "employee_gross_compensation",
    )
    rows = [
        # E1: rehired later as active -> newer 2020-01-01 row wins
        ("E1", False, "2010-01-01", 90_000.0),
        ("E1", True, "2020-01-01", 50_000.0),
        # E2: older row active, newer row inactive -> newer inactive row wins -> excluded
        ("E2", True, "2011-01-01", 70_000.0),
        ("E2", False, "2022-01-01", 80_000.0),
        # E3: same hire date tie -> higher pay wins
        ("E3", True, "2012-06-01", 40_000.0),
        ("E3", True, "2012-06-01", 60_000.0),
        # E4: valid hire date beats NULL / unparseable duplicate row
        ("E4", True, None, 120_000.0),
        ("E4", True, "2014-03-01", 40_000.0),
    ]
    _write_parquet(tmp_path / "ws" / "data" / "census.parquet", cols, rows)

    result = FileService(tmp_path).analyze_hire_date_split(
        "ws", "data/census.parquet", "2013-01-01"
    )

    # Survivors: E1 ($50k, 2020-01-01), E3 ($60k, 2012-06-01), E4 ($40k, 2014-03-01)
    assert result["total_headcount"] == 3
    assert result["total_pay"] == pytest.approx(150_000.0)
    assert result["hired_before"]["headcount"] == 1
    assert result["hired_before"]["pay"] == pytest.approx(60_000.0)
    assert result["hired_on_or_after"]["headcount"] == 2
    assert result["hired_on_or_after"]["pay"] == pytest.approx(90_000.0)
    assert result["missing_hire_date"]["headcount"] == 0


def test_reads_only_the_columns_the_engine_reads(tmp_path: Path) -> None:
    """Alias columns are invisible to staging, so the preview must not use them."""
    cols = ("employee_id", "active", "hire_date", "salary")
    rows = [
        ("A", "yes", "2011-05-01", 50_000),
        ("B", "", "2015-05-01", 50_000),  # NULL active counts as active
        ("C", "inactive", "2011-05-01", 99_000),
    ]
    _write_csv(tmp_path / "ws" / "data" / "census.csv", cols, rows)

    result = FileService(tmp_path).analyze_hire_date_split(
        "ws", "data/census.csv", "2013-01-01"
    )

    assert result["pay_column"] is None
    assert result["total_headcount"] == 2
    assert result["missing_hire_date"]["headcount"] == 2
    assert result["census_rows_missing_hire_date"] == 3


def test_population_is_the_workforce_the_run_starts_with(tmp_path: Path) -> None:
    cols = (
        "employee_id",
        "status",
        "employee_hire_date",
        "employee_termination_date",
        "employee_gross_compensation",
    )
    rows = [
        ("E1", "Active", "2010-01-01", None, 40_000.0),
        ("E2", "Terminated", "2015-01-01", None, 60_000.0),  # status is not read
        ("E3", "Active", "2010-01-01", "2024-06-30", 99_000.0),  # left: excluded
        ("E4", "Active", None, "2024-06-30", 99_000.0),  # left, no hire date
    ]
    _write_parquet(tmp_path / "ws" / "data" / "terms.parquet", cols, rows)

    result = FileService(tmp_path).analyze_hire_date_split(
        "ws", "data/terms.parquet", "2013-01-01"
    )

    assert result["population"] == STARTING
    assert result["total_headcount"] == 2
    assert result["total_pay"] == pytest.approx(100_000.0)
    assert result["hired_before"]["headcount"] == 1
    assert result["hired_on_or_after"]["headcount"] == 1
    assert result["missing_hire_date"]["headcount"] == 0
    # The staging contract covers every row, so the departed row still counts.
    assert result["census_rows_missing_hire_date"] == 1


def test_handles_missing_hire_date_pay_and_status_columns(tmp_path: Path) -> None:
    cols = ("employee_id",)
    rows = [("E1",), ("E2",)]
    _write_parquet(tmp_path / "ws" / "data" / "minimal.parquet", cols, rows)

    result = FileService(tmp_path).analyze_hire_date_split(
        "ws", "data/minimal.parquet", "2013-01-01"
    )

    assert result["population"] == EVERYONE
    assert result["pay_column"] is None
    assert result["total_headcount"] == 2
    assert result["total_pay"] == 0.0
    assert result["missing_hire_date"] == {
        "headcount": 2,
        "pay": 0.0,
        "pay_share": 0.0,
    }


def test_handles_zero_total_pay(tmp_path: Path) -> None:
    cols = ("employee_id", "employee_hire_date", "employee_gross_compensation")
    rows = [("E1", "2010-01-01", 0.0), ("E2", "2015-01-01", None)]
    _write_parquet(tmp_path / "ws" / "data" / "zero.parquet", cols, rows)

    result = FileService(tmp_path).analyze_hire_date_split(
        "ws", "data/zero.parquet", "2013-01-01"
    )

    assert result["population"] == EVERYONE
    assert result["total_headcount"] == 2
    assert result["total_pay"] == 0.0
    assert result["hired_before"] == {"headcount": 1, "pay": 0.0, "pay_share": 0.0}
    assert result["hired_on_or_after"] == {"headcount": 1, "pay": 0.0, "pay_share": 0.0}
    assert result["missing_hire_date"] == {"headcount": 0, "pay": 0.0, "pay_share": 0.0}


def test_endpoint_supports_workspace_and_scenario_paths_and_rejects_bad_inputs(
    client_factory: Any, tmp_path: Path
) -> None:
    client = client_factory(None)
    ws_root = tmp_path / "workspaces" / "ws"
    cols = (
        "employee_id",
        "active",
        "employee_hire_date",
        "employee_gross_compensation",
    )
    _write_parquet(
        ws_root / "data" / "census.parquet",
        cols,
        [("E1", True, "2010-01-01", 80_000.0)],
    )
    _write_parquet(
        ws_root / "scenarios" / "sc1" / "data" / "census.parquet",
        cols,
        [("E1", True, "2020-01-01", 90_000.0)],
    )

    url = "/api/workspaces/ws/analyze-hire-date-split"
    ws_resp = client.post(
        url, json={"file_path": "data/census.parquet", "cutoff_date": "2015-01-01"}
    )
    assert ws_resp.status_code == 200, ws_resp.text
    ws_body = ws_resp.json()
    assert ws_body["hired_before"]["headcount"] == 1
    assert ws_body["hired_on_or_after"]["headcount"] == 0
    assert "E1" not in ws_resp.text  # No employee IDs leave the API

    sc_resp = client.post(
        url,
        json={
            "file_path": "scenarios/sc1/data/census.parquet",
            "cutoff_date": "2015-01-01",
        },
    )
    assert sc_resp.status_code == 200, sc_resp.text
    sc_body = sc_resp.json()
    assert sc_body["hired_before"]["headcount"] == 0
    assert sc_body["hired_on_or_after"]["headcount"] == 1

    # Missing census file -> 422
    missing = client.post(
        url, json={"file_path": "data/missing.parquet", "cutoff_date": "2015-01-01"}
    )
    assert missing.status_code == 422

    # Path traversal outside workspace -> 400
    outside = client.post(
        url, json={"file_path": "../other/census.parquet", "cutoff_date": "2015-01-01"}
    )
    assert outside.status_code == 400


@pytest.mark.parametrize(
    "bad_date",
    [
        "",
        "   ",
        "2013-1-1",
        "01/01/2013",
        "2023-02-29",
        "2013-01-01T00:00:00",
        1700000000,
        True,
        None,
    ],
)
def test_endpoint_enforces_strict_iso_date(
    client_factory: Any, tmp_path: Path, bad_date: Any
) -> None:
    client = client_factory(None)
    url = "/api/workspaces/ws/analyze-hire-date-split"
    response = client.post(
        url, json={"file_path": "data/census.parquet", "cutoff_date": bad_date}
    )
    assert response.status_code == 422


def test_endpoint_requires_api_token_when_configured(
    client_factory: Any, tmp_path: Path
) -> None:
    token = "test-shared-secret-token-1428"
    client = client_factory(token)
    ws_root = tmp_path / "workspaces" / "ws"
    _write_parquet(
        ws_root / "data" / "census.parquet",
        ("employee_id", "active", "employee_hire_date", "employee_gross_compensation"),
        [("E1", True, "2024-02-29", 75_000.0)],
    )
    url = "/api/workspaces/ws/analyze-hire-date-split"
    payload = {"file_path": "data/census.parquet", "cutoff_date": "2024-02-29"}

    assert client.post(url, json=payload).status_code == 401
    authed = client.post(
        url, json=payload, headers={"Authorization": f"Bearer {token}"}
    )
    assert authed.status_code == 200
    assert authed.json()["hired_on_or_after"]["headcount"] == 1
