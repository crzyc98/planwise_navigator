"""Where dbt runs put DuckDB spill files.

With no `temp_directory` var, the on-run-start hook leaves DuckDB's own default
in place: a `<database>.tmp` directory beside the database file, which DuckDB
removes when the connection closes. A set var is quoted for SQL.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml
from jinja2 import Environment

from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars

pytestmark = [pytest.mark.fast, pytest.mark.dbt]

ROOT = Path(__file__).resolve().parents[2]
MACRO = ROOT / "dbt/macros/utils/duckdb_temp_directory.sql"
PROJECT = ROOT / "dbt/dbt_project.yml"


def _render(dbt_vars: dict[str, Any]) -> str:
    # Strip only the macro source so the macro's own whitespace control is tested.
    source = MACRO.read_text(encoding="utf-8").strip()
    template = Environment().from_string(source + "{{ duckdb_temp_directory() }}")
    return template.render(var=lambda key, default=None: dbt_vars.get(key, default))


def _temp_directory_setting(connection: duckdb.DuckDBPyConnection) -> Path:
    row = connection.execute("SELECT current_setting('temp_directory')").fetchone()
    assert row is not None
    return Path(row[0])


@pytest.mark.parametrize("value", [None, "", "   ", "\t"])
def test_hook_is_empty_when_the_var_is_unset_or_blank(value: str | None) -> None:
    dbt_vars = {} if value is None else {"temp_directory": value}
    assert _render(dbt_vars) == ""


def test_hook_sets_the_given_directory(tmp_path: Path) -> None:
    spill = tmp_path / "spill dir"
    sql = _render({"temp_directory": str(spill)})
    with duckdb.connect(str(tmp_path / "run.duckdb")) as connection:
        connection.execute(sql)
        assert _temp_directory_setting(connection) == spill


def test_hook_quotes_the_directory_for_sql(tmp_path: Path) -> None:
    spill = tmp_path / "o'brien's spill"
    sql = _render({"temp_directory": str(spill)})
    assert "o''brien''s spill" in sql
    with duckdb.connect(str(tmp_path / "run.duckdb")) as connection:
        connection.execute(sql)
        assert _temp_directory_setting(connection) == spill


def test_project_has_no_fixed_spill_or_profile_paths() -> None:
    text = PROJECT.read_text(encoding="utf-8")
    project = yaml.safe_load(text)
    assert "temp_directory" not in project["vars"]
    assert "profile_output_dir" not in project["vars"]
    spill_hooks = [h for h in project["on-run-start"] if "temp_directory" in h]
    assert spill_hooks == ["{{ duckdb_temp_directory() }}"]
    assert "/tmp/" not in text


def test_unused_profile_output_dir_var_is_not_accepted() -> None:
    problems = validate_dbt_vars({"profile_output_dir": "/var/profiles"})
    assert [problem["field"] for problem in problems] == ["profile_output_dir"]


def test_duckdb_default_spills_beside_the_database_and_cleans_up(
    tmp_path: Path,
) -> None:
    database = tmp_path / "run.duckdb"
    spill = database.with_name("run.duckdb.tmp")
    connection = duckdb.connect(str(database))
    try:
        assert _temp_directory_setting(connection) == spill
        connection.execute("SET memory_limit = '16MB'; SET threads = 1")
        connection.execute(
            "CREATE TABLE t AS SELECT md5(range::VARCHAR) AS s FROM range(500000)"
        )
        connection.execute(
            "SELECT count(*) FROM (SELECT s, count(*) FROM t GROUP BY s)"
        ).fetchone()
        assert spill.is_dir()
    finally:
        connection.close()
    assert not spill.exists()
