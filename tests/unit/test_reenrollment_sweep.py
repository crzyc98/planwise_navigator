"""Execute production candidate selection and sweep schedules in DuckDB."""

from pathlib import Path
from typing import Any

import duckdb
from jinja2 import Environment, StrictUndefined
import pytest
from pydantic import ValidationError

from planalign_orchestrator.config import load_simulation_config
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars
from planalign_orchestrator.config.export import to_dbt_vars
from planalign_orchestrator.config.workforce import ReenrollmentSweepSettings
from tests.helpers.dbt_jinja import require_number, require_optional_iso_date

pytestmark = pytest.mark.fast
DBT = Path(__file__).resolve().parents[2] / "dbt"
# #1227 acquisition macros as they render for a scenario without acquisitions.
NO_ACQUISITIONS: dict[str, Any] = {
    "acquisitions_with_starting_participation": lambda: [],
    "acquisition_cohort": lambda employee_id: "",
}


def render(source: str, **variables: Any) -> str:
    macros = "\n".join(
        (DBT / "macros" / name).read_text()
        for name in ("enrollment_eligibility.sql", "reenrollment_sweep.sql")
    )
    return (
        Environment(undefined=StrictUndefined)
        .from_string(macros + source)
        .render(
            require_number=require_number,
            require_optional_iso_date=require_optional_iso_date,
            var=lambda name, default=None: variables.get(name, default),
            **{"return": lambda value: value},
            **NO_ACQUISITIONS,
        )
    )


@pytest.mark.parametrize(
    "interval,first,years",
    [
        (3, None, [2028, 2031]),
        (1, None, list(range(2026, 2033))),
        (2, 2027, [2027, 2029, 2031]),
        (2, 2023, [2025, 2027, 2029, 2031]),
    ],
)
def test_sweep_schedule(interval: int, first: int | None, years: list[int]) -> None:
    sql = render(
        "SELECT year FROM range(2025, 2033) t(year) WHERE "
        f"{{{{ is_reenrollment_sweep_year('year', 'TRUE', '{interval}', '{first if first is not None else 'NULL'}') }}}}"
    )
    with duckdb.connect() as conn:
        assert [row[0] for row in conn.execute(sql).fetchall()] == years


@pytest.mark.parametrize(
    "field,value",
    [
        ("interval_years", 0),
        ("interval_years", -1),
        ("interval_years", 1.5),
        ("interval_years", True),
        ("first_year", 2027.5),
        ("first_year", True),
    ],
)
def test_config_rejects_invalid_sweep_values(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        ReenrollmentSweepSettings.model_validate({field: value})
    assert validate_dbt_vars({f"reenrollment_sweep_{field}": value})


def test_default_and_yaml_export() -> None:
    config = load_simulation_config("config/simulation_config.yaml")
    assert (
        config.enrollment.auto_enrollment.reenrollment_sweep
        == ReenrollmentSweepSettings()
    )
    config.enrollment.auto_enrollment.reenrollment_sweep = ReenrollmentSweepSettings(
        enabled=True, interval_years=2, first_year=2027
    )
    variables = to_dbt_vars(config)
    assert {
        key: value
        for key, value in variables.items()
        if key.startswith("reenrollment_sweep_")
    } == {
        "reenrollment_sweep_enabled": True,
        "reenrollment_sweep_interval_years": 2,
        "reenrollment_sweep_first_year": 2027,
        "reenrollment_sweep_method": "enroll_at_default",
        "reenrollment_sweep_include_non_contributors": True,
        "reenrollment_sweep_include_below_default": False,
        "reenrollment_sweep_include_below_aip_cap": False,
        "reenrollment_sweep_decline_probability": 0.10,
    }
    assert not validate_dbt_vars(variables)


def enrollment_source() -> str:
    source = (DBT / "models/intermediate/int_enrollment_events.sql").read_text()
    inputs = (DBT / "macros/reenrollment_sweep_inputs.sql").read_text()
    body = inputs[
        inputs.index("parameter_rows AS (") : inputs.rindex("{% endmacro %}")
    ].strip()
    return source.replace("{{ reenrollment_sweep_inputs() }}", body)


def candidate_sql(year: int) -> str:
    source = enrollment_source()
    # Execute the actual candidate-selection CTE, supplying its two input relations.
    start = source.index("auto_enrollment_eligible_population AS (")
    end = source.index("eligible_for_enrollment AS (", start)
    cte = source[start:end].rstrip().removesuffix(",")
    return render(
        "WITH "
        + cte
        + " SELECT employee_id FROM auto_enrollment_eligible_population WHERE is_auto_enrollment_eligible ORDER BY employee_id",
        simulation_year=year,
        start_year=2025,
    )


@pytest.mark.parametrize("include_zero", [False, True])
@pytest.mark.parametrize("scope", ["new_hires_only", "all_eligible_employees"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("year", [2026, 2027, 2028, 2029])
def test_candidates(scope: str, enabled: bool, year: int, include_zero: bool) -> None:
    with duckdb.connect() as conn:
        conn.execute(
            """CREATE TABLE active_workforce AS
          SELECT employee_id, DATE '2021-01-01' AS employee_hire_date,
            ?::INTEGER AS simulation_year, 'active' AS employment_status,
            ?::VARCHAR AS auto_enrollment_scope, TRUE AS is_plan_eligible,
            FALSE AS is_plan_ineligible_override, DATE '2021-02-01' AS plan_eligibility_date,
            DATE '2021-02-01' AS eligibility_effective_date,
            45 AS auto_enrollment_window_days,
            ?::BOOLEAN AS reenrollment_sweep_enabled, 2 AS reenrollment_sweep_interval_years,
            2027 AS reenrollment_sweep_first_year, TRUE AS reenrollment_sweep_include_non_contributors
          FROM (VALUES ('optout'), ('zero'), ('never'), ('contributor'), ('ineligible'), ('cutoff'), ('inactive'), ('late'), ('aged_in')) t(employee_id)""",
            [year, scope, enabled],
        )
        conn.execute(
            """CREATE TABLE previous_enrollment_state AS
          SELECT employee_id, employee_id IN ('zero', 'contributor') AS was_enrolled_previously,
            employee_id IN ('optout', 'zero') AS ever_opted_out,
            CASE WHEN employee_id = 'contributor' THEN 0.06 ELSE 0 END AS current_deferral_rate,
            current_deferral_rate AS sweep_deferral_rate, NULL::DATE AS latest_opt_out_date
          FROM active_workforce;
          UPDATE active_workforce SET is_plan_eligible = FALSE WHERE employee_id = 'ineligible';
          UPDATE active_workforce SET employee_hire_date = DATE '2019-01-01' WHERE employee_id = 'cutoff';
          UPDATE active_workforce SET employment_status = 'terminated' WHERE employee_id = 'inactive';
          UPDATE active_workforce SET is_plan_eligible = FALSE, plan_eligibility_date = DATE '2035-01-01' WHERE employee_id = 'late';
          -- #1464: reaches the minimum age this year, long after the plan entry date
          UPDATE active_workforce SET eligibility_effective_date = MAKE_DATE(simulation_year, 1, 1) WHERE employee_id = 'aged_in';"""
        )
        conn.execute(
            "UPDATE active_workforce SET reenrollment_sweep_include_non_contributors = ?",
            [include_zero],
        )
        ids = {row[0] for row in conn.execute(candidate_sql(year)).fetchall()}
        sweep_year = enabled and include_zero and year in (2027, 2029)
        expected = (
            {"optout", "zero", "never", "cutoff", "aged_in"}
            if sweep_year
            else (
                {"never", "aged_in"}
                if scope == "all_eligible_employees"
                else {"aged_in"}
            )
        )
        assert ids == expected
        # The periodic sweep itself is inactive between sweep years, even when
        # ordinary all-eligible AE can still select a never-enrolled employee.
        sweep_ids = conn.execute(
            render(
                "SELECT aw.employee_id FROM active_workforce aw LEFT JOIN previous_enrollment_state pe USING (employee_id) WHERE {{ is_reenrollment_sweep_candidate('aw', 'pe') }}"
            )
        ).fetchall()
        assert {row[0] for row in sweep_ids} == (
            {"optout", "zero", "never", "cutoff", "aged_in"} if sweep_year else set()
        )


def test_per_design_sweep_schedule_and_defaults() -> None:
    from planalign_orchestrator.config.plan_design import AutoEnrollmentParameterSet

    terms = AutoEnrollmentParameterSet(
        default_deferral_rate=0.07,
        window_days=30,
        scope="new_hires_only",
        reenrollment_sweep={"enabled": True, "interval_years": 2, "first_year": 2027},
    )
    assert terms.reenrollment_sweep.first_year == 2027
    with pytest.raises(ValidationError):
        AutoEnrollmentParameterSet(
            default_deferral_rate=0.07,
            window_days=30,
            scope="new_hires_only",
            reenrollment_sweep={"interval_years": 0},
        )
    source = (DBT / "macros/get_plan_design_parameters.sql").read_text()
    from tests.unit.test_easy_enroll import _plan_parameters

    active = _plan_parameters(0.01)
    active["auto_enrollment"][
        "reenrollment_sweep"
    ] = terms.reenrollment_sweep.model_dump()
    sql = render(
        source
        + "WITH parameters AS ({{ get_plan_design_parameters(var('plan_design_parameters')) }}) SELECT plan_design_id FROM parameters WHERE {{ is_reenrollment_sweep_year('2027', 'reenrollment_sweep_enabled', 'reenrollment_sweep_interval_years', 'reenrollment_sweep_first_year') }}",
        plan_design_parameters={"on": active, "off": _plan_parameters(0.01)},
    )
    with duckdb.connect() as conn:
        assert conn.execute(sql).fetchall() == [("on",)]


def render_events(source: str, **variables: Any) -> str:
    macros = "\n".join(
        (DBT / "macros" / name).read_text()
        for name in (
            "utils/subsystem_seed.sql",
            "self_directed_enrollment_rate.sql",
            "deferral_change.sql",
        )
    )
    return (
        Environment(undefined=StrictUndefined)
        .from_string(
            "\n".join(
                (DBT / "macros" / name).read_text()
                for name in ("enrollment_eligibility.sql", "reenrollment_sweep.sql")
            )
            + macros
            + source
        )
        .render(
            require_number=require_number,
            require_optional_iso_date=require_optional_iso_date,
            var=lambda name, default=None: variables.get(name, default),
            ref=lambda name: name,
            config=lambda **kwargs: "",
            target={"schema": "main"},
            is_incremental=lambda: False,
            **{"return": lambda value: value},
            **NO_ACQUISITIONS,
        )
    )


@pytest.mark.parametrize("method", ["enroll_at_default", "into_aip"])
@pytest.mark.parametrize("opt_out_rate", [0.0, 1.0])
def test_sweep_election_and_repeat_optout_survive_final_deduplication(
    opt_out_rate: float,
    method: str,
) -> None:
    source = enrollment_source()
    candidates = source[
        source.index("eligible_for_enrollment AS (") : source.index(
            "-- Epic E053: Voluntary Enrollment Events Integration"
        )
    ]
    optouts = source[
        source.index("opt_out_candidates_raw AS (") : source.index(
            "-- Combine all enrollment-related events"
        )
    ]
    # Keep real candidate, election, opt-out, deduplication and final projection SQL.
    tail = source[source.index("all_enrollment_events AS (") :]
    sql = render_events(
        "{% set flat_new_hire_opt_out_rate = none %}WITH "
        + candidates
        + optouts
        + tail,
        easy_enroll_enabled=False,
        simulation_year=2027,
        start_year=2025,
        opt_out_rate_target=opt_out_rate,
        opt_out_multipliers_age=[{"min": 0, "multiplier": 1}],
        opt_out_multipliers_income=[{"min": 0, "multiplier": 1}],
    )
    with duckdb.connect() as conn:
        stable = (
            Environment()
            .from_string((DBT / "macros/utils/stable_hash.sql").read_text())
            .module
        )
        conn.execute(getattr(stable, "install_stable_hash")())
        conn.execute("""CREATE TABLE active_workforce AS SELECT employee_id,
          'synthetic' AS employee_ssn, DATE '2021-01-01' AS employee_hire_date,
          2027 AS simulation_year, 'active' AS employment_status,
          'new_hires_only' AS auto_enrollment_scope, TRUE AS is_plan_eligible,
          FALSE AS is_plan_ineligible_override, DATE '2021-02-01' AS plan_eligibility_date,
            DATE '2021-02-01' AS eligibility_effective_date,
          TRUE AS reenrollment_sweep_enabled, 2 AS reenrollment_sweep_interval_years,
          2027 AS reenrollment_sweep_first_year, TRUE AS reenrollment_sweep_include_non_contributors, 40 AS current_age, 6 AS current_tenure,
          75000 AS current_compensation, 1 AS level_id, '35-44' AS age_band,
          '5-9' AS tenure_band, 0.06 AS auto_enrollment_default_deferral_rate,
          45 AS auto_enrollment_window_days, 'enroll_at_default' AS reenrollment_sweep_method,
          0.01 AS deferral_escalation_increment
          FROM (VALUES ('optout'), ('zero'), ('never')) t(employee_id);
          CREATE TABLE previous_enrollment_state AS SELECT employee_id,
            employee_id = 'zero' AS was_enrolled_previously,
            employee_id != 'never' AS ever_opted_out, 0 AS current_deferral_rate,
            0 AS sweep_deferral_rate, NULL::DATE AS latest_opt_out_date,
            DATE '2025-02-01' AS previous_enrollment_date, 'auto' AS enrollment_source,
            2 AS years_since_first_enrollment FROM active_workforce;
          CREATE TABLE int_employee_termination_dates AS SELECT employee_id,
            simulation_year, NULL::DATE AS termination_date FROM active_workforce;""")
        conn.execute(
            "UPDATE active_workforce SET reenrollment_sweep_method = ?", [method]
        )
        # Empty employee-initiated channels: those retain their existing priority.
        schema = render_events(
            "WITH "
            + candidates.rstrip().removesuffix(",")
            + " SELECT * FROM enrollment_events WHERE FALSE",
            simulation_year=2027,
        )
        for table in (
            "voluntary_enrollment_events",
            "proactive_voluntary_enrollment_events",
            "year_over_year_enrollment_events",
        ):
            conn.execute(f"CREATE TABLE {table} AS {schema}")
        result = conn.execute(sql).fetchdf()
        enrollments = result[result.event_type == "enrollment"]
        assert set(enrollments.employee_id) == {"optout", "zero", "never"}
        assert set(enrollments.event_category) == {"auto_enrollment"}
        assert set(enrollments.employee_deferral_rate) == {
            0.01 if method == "into_aip" else 0.06
        }
        assert enrollments.event_details.str.startswith("Re-enrollment sweep - ").all()
        assert len(result[result.event_type == "enrollment_change"]) == int(
            3 * opt_out_rate
        )
        assert (
            conn.execute(sql)
            .fetchdf()
            .drop(columns="created_at")
            .equals(result.drop(columns="created_at"))
        )
        if method == "into_aip" and opt_out_rate == 0:
            assert_zero_sweep_escalates_next_year(conn, sql)


@pytest.mark.parametrize(
    "enabled,year,violations",
    [
        (False, 2027, 1),
        (True, 2026, 1),
        (True, 2027, 0),
        (True, 2028, 1),
        (True, 2029, 0),
    ],
)
def test_post_optout_guard_checks_each_election_even_if_employee_opts_out_again(
    enabled: bool, year: int, violations: int
) -> None:
    source = (DBT / "tests/data_quality/test_enrollment_after_optout.sql").read_text()
    sql = render_events(
        source,
        simulation_year=year,
        reenrollment_sweep_enabled=enabled,
        reenrollment_sweep_interval_years=2,
        reenrollment_sweep_first_year=2027,
    )
    with duckdb.connect() as conn:
        conn.execute(
            """CREATE TABLE fct_yearly_events AS
          SELECT 'employee' AS employee_id, 'default' AS scenario_id,
            year AS simulation_year, MAKE_DATE(year, month, 15) AS effective_date,
            type AS event_type, category AS event_category, details AS event_details
          FROM (VALUES (2025, 6, 'enrollment_change', 'enrollment_opt_out', 'opt-out'),
            (?, 1, 'enrollment', 'auto_enrollment', 'Re-enrollment sweep - 6%'),
            (?, 6, 'enrollment_change', 'enrollment_opt_out', 'opt-out')) t(year,month,type,category,details)""",
            [year, year],
        )
        conn.execute(
            """CREATE TABLE int_plan_design_assignment_accumulator AS SELECT DISTINCT
            employee_id, scenario_id, simulation_year, 'default' AS plan_design_id
          FROM fct_yearly_events;"""
        )
        assert len(conn.execute(sql).fetchall()) == violations


def _accumulator_rate_sql(first_year: bool) -> str:
    source = (
        DBT / "models/intermediate/int_deferral_rate_state_accumulator.sql"
    ).read_text()
    branch = source[
        source.index(
            "first_year_state AS (" if first_year else "subsequent_year_state AS ("
        ) :
    ]
    # Rendered through the shared macro, exactly as the accumulator calls it.
    rate = branch[
        branch.index("{{ rate_before_voluntary_change(") : branch.index(
            "}} as rate_before_voluntary_change,"
        )
        + len("}}")
    ]
    joins = branch[
        branch.index("    FROM current_year_workforce w") : branch.index(
            "    CROSS JOIN irs_limits il"
        )
        + len("    CROSS JOIN irs_limits il")
    ]
    return (
        Environment(undefined=StrictUndefined)
        .from_string(
            (DBT / "macros/deferral_change.sql").read_text()
            + "SELECT "
            + rate
            + " AS rate "
            + joins
        )
        .render(
            ref=lambda name: name,
            simulation_year=2027,
            scenario_id="default",
            require_number=require_number,
            var=lambda name, default=None: default,
            irs_402g_limit_for_age=lambda *args: "23500",
        )
    )


def _accumulator_inputs(
    conn: duckdb.DuckDBPyConnection, sweep: bool, later: bool, optout: bool
) -> None:
    conn.execute(
        """CREATE TABLE current_year_workforce AS SELECT 'employee' AS employee_id,
      75000 AS employee_compensation, DATE '1987-01-01' AS employee_birth_date, 40 AS current_age;
      CREATE TABLE int_plan_design_assignment_accumulator AS SELECT 'employee' AS employee_id,
        'default' AS scenario_id, 'default' AS plan_design_id, 2027 AS simulation_year;
      CREATE TABLE previous_year_state AS SELECT 'employee' AS employee_id, 0.0 AS previous_deferral_rate;
      CREATE TABLE baseline_deferral_rates AS SELECT 'employee' AS employee_id, 0.06 AS fallback_rate;
      CREATE TABLE irs_limits AS SELECT 1 AS placeholder;
      CREATE TABLE current_year_match_response AS SELECT 'employee' AS employee_id,
        0.08 AS match_responsive_rate, 1 AS rn, DATE '2027-01-01' AS effective_date WHERE FALSE;"""
    )
    conn.execute(
        """CREATE TABLE current_year_new_enrollments AS SELECT 'employee' AS employee_id,
      ?::BOOLEAN AS is_reenrollment_sweep, 0.02 AS initial_deferral_rate,
      1 AS rn, DATE '2027-01-15' AS enrollment_date""",
        [sweep],
    )
    conn.execute(
        "CREATE TABLE first_year_enrolled_employees AS SELECT * FROM current_year_new_enrollments"
    )
    conn.execute(
        """CREATE TABLE current_year_escalations AS SELECT 'employee' AS employee_id,
      0.03 AS new_deferral_rate, 0.01 AS escalation_rate, 0.10 AS max_escalation_rate,
      1 AS rn, MAKE_DATE(2027, ?, 1) AS effective_date""",
        [2 if later else 1],
    )
    conn.execute(
        "CREATE TABLE current_year_opt_outs AS SELECT 'employee' AS employee_id WHERE ?",
        [optout],
    )


@pytest.mark.parametrize("first_year", [False, True])
@pytest.mark.parametrize(
    "sweep,later,optout,expected",
    [
        (True, False, False, 0.02),
        (True, True, False, 0.03),
        (True, False, True, 0.0),
        (False, False, False, 0.03),
    ],
)
def test_sweep_replaces_earlier_rate_decisions_in_both_accumulator_branches(
    first_year: bool, sweep: bool, later: bool, optout: bool, expected: float
) -> None:
    with duckdb.connect() as conn:
        _accumulator_inputs(conn, sweep, later, optout)
        rate = conn.execute(_accumulator_rate_sql(first_year)).fetchone()
        assert rate is not None
        assert float(rate[0]) == expected


def sweep_candidate_inputs(
    conn: duckdb.DuckDBPyConnection,
    year: int,
    optout_date: str,
    prior_rate: float,
    pending_date: str | None,
) -> None:
    conn.execute("""CREATE TABLE active_workforce AS SELECT 'late_hire' AS employee_id,
      DATE '2025-12-27' AS employee_hire_date, 2026 AS simulation_year,
      'active' AS employment_status, 'all_eligible_employees' AS auto_enrollment_scope,
      TRUE AS is_plan_eligible, FALSE AS is_plan_ineligible_override,
      DATE '2025-12-27' AS plan_eligibility_date,
      DATE '2025-12-27' AS eligibility_effective_date, 45 AS auto_enrollment_window_days,
      TRUE AS reenrollment_sweep_enabled, 1 AS reenrollment_sweep_interval_years,
      NULL::INTEGER AS reenrollment_sweep_first_year, TRUE AS reenrollment_sweep_include_non_contributors;
      CREATE TABLE stg_prior_enrollment_state AS SELECT employee_id,
        DATE '2026-02-10' AS enrollment_date, FALSE AS is_enrolled, TRUE AS ever_opted_out,
        0 AS current_deferral_rate, 'fct_yearly_events' AS enrollment_source FROM active_workforce;
      CREATE TABLE fct_yearly_events (employee_id VARCHAR, scenario_id VARCHAR,
        simulation_year INTEGER, effective_date DATE, event_type VARCHAR,
        event_details VARCHAR, employee_deferral_rate DECIMAL(5,4), event_sequence INTEGER, event_id VARCHAR);
    """)
    conn.execute(
        """INSERT INTO fct_yearly_events VALUES
      ('late_hire', 'default', 2025, ?, 'enrollment_change', 'opt-out', 0, 2, 'optout'),
      ('late_hire', 'default', 2025, '2026-02-10', 'enrollment', 'Auto-enrollment', .02, 1, 'enroll')""",
        [optout_date],
    )
    conn.execute(
        """CREATE TABLE int_deferral_rate_state_accumulator AS
      SELECT employee_id, 'default' AS scenario_id, 2025 AS simulation_year,
        ?::DECIMAL(5,4) AS current_deferral_rate, FALSE AS aip_participant
      FROM active_workforce""",
        [prior_rate],
    )
    conn.execute("UPDATE active_workforce SET simulation_year = ?", [year])
    conn.execute(
        "UPDATE int_deferral_rate_state_accumulator SET simulation_year = ?",
        [year - 1],
    )
    if pending_date:
        conn.execute(
            "UPDATE fct_yearly_events SET effective_date = ? WHERE event_id = 'enroll'",
            [pending_date],
        )


@pytest.mark.parametrize(
    "year,optout_date,prior_rate,pending_date,expected",
    [
        (
            2026,
            "2026-03-12",
            0.0,
            None,
            False,
        ),  # Late-year hire: opt-out still pending.
        (2026, "2026-01-15", 0.0, None, False),  # Equal dates are not after opt-out.
        (2026, "2026-01-14", 0.0, None, True),
        (2026, "2025-06-15", 0.02, None, False),  # Stale unenrolled projection.
        (
            2026,
            "2025-06-15",
            0.0,
            "2026-01-10",
            False,
        ),  # Pending enrollment now effective.
        (2026, "2026-01-14", 0.02, None, True),  # Pending opt-out now effective.
        (2026, "2027-03-12", 0.0, None, False),
        (2027, "2026-03-12", 0.0, None, True),  # Prior opt-out has now taken effect.
        (
            2027,
            "2026-03-12",
            0.02,
            None,
            False,
        ),  # Positive state always blocks a repeat sweep.
    ],
)
def test_sweep_uses_effective_optout_and_deferral_state(
    year: int,
    optout_date: str,
    prior_rate: float,
    pending_date: str | None,
    expected: bool,
) -> None:
    source = enrollment_source()
    ctes = source[
        source.index("prior_sweep_events AS (") : source.index(
            "eligible_for_enrollment AS ("
        )
    ]
    sql = render_events(
        "WITH "
        + ctes.rstrip().removesuffix(",")
        + " SELECT employee_id FROM auto_enrollment_eligible_population WHERE is_auto_enrollment_eligible",
        simulation_year=year,
    )
    with duckdb.connect() as conn:
        sweep_candidate_inputs(conn, year, optout_date, prior_rate, pending_date)
        assert conn.execute(sql).fetchall() == ([("late_hire",)] if expected else [])


def contributor_inputs(conn: duckdb.DuckDBPyConnection) -> None:
    """Boundary rates and an earlier escalation that reaches the cap."""
    conn.execute("""CREATE TABLE active_workforce AS
      SELECT employee_id, 'synthetic' AS employee_ssn, 'default' AS plan_design_id,
        2027 AS simulation_year, DATE '2010-01-01' AS employee_hire_date,
        'active' AS employment_status, TRUE AS is_plan_eligible,
        FALSE AS is_plan_ineligible_override, DATE '2010-01-01' AS plan_eligibility_date,
        45 AS auto_enrollment_window_days, TRUE AS reenrollment_sweep_enabled,
        1 AS reenrollment_sweep_interval_years, 2027 AS reenrollment_sweep_first_year,
        TRUE AS reenrollment_sweep_include_below_default,
        TRUE AS reenrollment_sweep_include_below_aip_cap,
        'enroll_at_default' AS reenrollment_sweep_method,
        0.10 AS reenrollment_sweep_decline_probability,
        .06 AS auto_enrollment_default_deferral_rate, .10 AS deferral_escalation_cap,
        75000 AS current_compensation, 40 AS current_age, 10 AS current_tenure,
        1 AS level_id, '35-44' AS age_band, '10+' AS tenure_band
      FROM (VALUES ('zero'), ('below_default'), ('at_default'), ('below_cap'),
        ('at_cap'), ('above_cap'), ('escalated_to_cap')) t(employee_id);
      CREATE TABLE previous_enrollment_state AS
      SELECT employee_id, NULL::DATE AS latest_opt_out_date,
        CASE employee_id WHEN 'zero' THEN 0 WHEN 'below_default' THEN .05
          WHEN 'at_default' THEN .06 WHEN 'below_cap' THEN .09
          WHEN 'at_cap' THEN .10 WHEN 'above_cap' THEN .11 ELSE .09 END AS sweep_deferral_rate,
        FALSE AS prior_aip_participant
      FROM active_workforce;
      CREATE TABLE int_deferral_rate_escalation_events AS
      SELECT employee_id, simulation_year, DATE '2027-01-01' AS effective_date,
        .10 AS new_deferral_rate, .01 AS escalation_rate, .10 AS max_escalation_rate
      FROM active_workforce WHERE employee_id = 'escalated_to_cap';
      CREATE TABLE int_deferral_match_response_events AS
      SELECT employee_id, simulation_year, DATE '2027-01-01' AS effective_date,
        .08 AS employee_deferral_rate FROM active_workforce WHERE FALSE;
      CREATE TABLE int_employee_termination_dates AS
      SELECT employee_id, simulation_year, NULL::DATE AS termination_date FROM active_workforce;
      CREATE TABLE config_irs_limits AS SELECT 2027 AS limit_year, 23500 AS base_limit,
        7500 AS catch_up_limit, 50 AS catch_up_age_threshold, 11250 AS super_catch_up_limit,
        60 AS super_catch_up_age_min, 63 AS super_catch_up_age_max;
    """)
    module = (
        Environment()
        .from_string((DBT / "macros/utils/stable_hash.sql").read_text())
        .module
    )
    conn.execute(getattr(module, "install_stable_hash")())


def contributor_sql(**variables: Any) -> str:
    from tests.unit.test_deferral_changes import render as render_model

    source = (
        DBT / "models/intermediate/events/int_reenrollment_sweep_candidates.sql"
    ).read_text()
    source = source.replace("{{ reenrollment_sweep_inputs() }},", "")
    return render_model(source, simulation_year=2027, **variables)


@pytest.mark.parametrize("method", ["enroll_at_default", "into_aip"])
@pytest.mark.parametrize(
    "below_default,below_cap,expected",
    [
        (True, False, {"below_default"}),
        (False, True, {"below_default", "at_default", "below_cap"}),
        (True, True, {"below_default", "at_default", "below_cap"}),
        (False, False, set()),
    ],
)
def test_contributor_groups_methods_and_boundaries(
    method: str, below_default: bool, below_cap: bool, expected: set[str]
) -> None:
    from tests.unit.test_deferral_changes import render as render_model

    with duckdb.connect() as conn:
        contributor_inputs(conn)
        conn.execute(
            """UPDATE active_workforce SET reenrollment_sweep_method = ?,
          reenrollment_sweep_include_below_default = ?, reenrollment_sweep_include_below_aip_cap = ?,
          reenrollment_sweep_decline_probability = 0""",
            [method, below_default, below_cap],
        )
        conn.execute(
            "CREATE TABLE int_reenrollment_sweep_candidates AS " + contributor_sql()
        )
        events = conn.execute(
            render_model(
                (
                    DBT / "models/intermediate/events/int_reenrollment_sweep_events.sql"
                ).read_text(),
                simulation_year=2027,
            )
        ).fetchdf()
        assert set(events.employee_id) == expected
        for row in events.itertuples():
            assert row.event_category == "reenrollment_sweep"
            assert row.event_type == "deferral_change"
            assert str(row.effective_date.date()) == "2027-01-15"
            old = float(row.prev_employee_deferral_rate)
            assert float(row.employee_deferral_rate) == (
                old if method == "into_aip" else max(old, 0.06)
            )


@pytest.mark.parametrize("probability", [0.0, 0.10, 1.0])
def test_contributor_declines_are_seeded_and_emit_no_event(probability: float) -> None:
    from tests.unit.test_deferral_changes import render as render_model

    with duckdb.connect() as conn:
        contributor_inputs(conn)
        conn.execute(
            "UPDATE active_workforce SET reenrollment_sweep_decline_probability = ?",
            [probability],
        )
        sql = contributor_sql(random_seed=42)
        first = conn.execute(sql).fetchdf()
        assert first.equals(conn.execute(sql).fetchdf())
        assert not first.decline_draw.equals(
            conn.execute(contributor_sql(random_seed=99)).fetchdf().decline_draw
        )
        assert (first.declined == (first.decline_draw < probability)).all()
        conn.execute("CREATE TABLE int_reenrollment_sweep_candidates AS " + sql)
        events = conn.execute(
            render_model(
                (
                    DBT / "models/intermediate/events/int_reenrollment_sweep_events.sql"
                ).read_text(),
                simulation_year=2027,
            )
        ).fetchdf()
        assert set(events.employee_id) == set(first.loc[~first.declined, "employee_id"])


@pytest.mark.parametrize(
    "field,value",
    [
        ("method", "unknown"),
        ("decline_probability", -0.1),
        ("decline_probability", 1.1),
        ("decline_probability", float("nan")),
    ],
)
def test_invalid_sweep_options(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        ReenrollmentSweepSettings.model_validate({field: value})
    assert validate_dbt_vars({f"reenrollment_sweep_{field}": value})


def assert_zero_sweep_escalates_next_year(
    conn: duckdb.DuckDBPyConnection, election_sql: str
) -> None:
    from tests.unit.test_easy_enroll import _render_sql

    conn.execute("CREATE TABLE int_enrollment_events AS " + election_sql)
    conn.execute(
        "CREATE TABLE fct_yearly_events AS SELECT * FROM int_enrollment_events"
    )
    conn.execute("""CREATE TABLE int_employee_compensation_by_year AS
      SELECT employee_id, employee_ssn, employee_hire_date, current_compensation AS employee_compensation,
        current_age, current_tenure, level_id, employment_status, 2028 AS simulation_year
      FROM active_workforce;
      CREATE TABLE int_plan_design_assignment_accumulator AS SELECT employee_id,
        'default' AS plan_design_id, 'default' AS scenario_id, 2028 AS simulation_year FROM active_workforce;
      CREATE TABLE int_synthetic_baseline_enrollment_events AS SELECT employee_id,
        employee_deferral_rate, effective_date FROM int_enrollment_events WHERE FALSE;
      CREATE TABLE stg_census_data AS SELECT employee_id, TRUE AS auto_escalation_opt_out FROM active_workforce;
      UPDATE int_employee_termination_dates SET simulation_year = 2028;
    """)
    conn.execute(
        _render_sql(
            """CREATE TABLE int_deferral_rate_state_accumulator AS
      SELECT employee_id, scenario_id, simulation_year, employee_deferral_rate AS current_deferral_rate,
        TRUE AS is_enrolled_flag, effective_date AS employee_enrollment_date,
        effective_date AS last_escalation_date,
        {{ reenrollment_aip_member('fct_yearly_events', 'e.employee_id', 'e.simulation_year', 'e.scenario_id') }} AS aip_participant
      FROM int_enrollment_events e""",
            deferral_escalation_enabled=False,
        )
    )
    events = conn.execute(
        _render_sql(
            (
                DBT
                / "models/intermediate/events/int_deferral_rate_escalation_events.sql"
            ).read_text(),
            simulation_year=2028,
            start_year=2025,
            reenrollment_sweep_enabled=True,
            deferral_escalation_enabled=False,
            deferral_escalation_hire_date_cutoff="2025-01-01",
        )
    ).fetchdf()
    assert set(events.employee_id) == {"optout", "zero", "never"}
    assert set(events.previous_deferral_rate) == {0.01}
    assert set(events.employee_deferral_rate) == {0.02}


@pytest.mark.parametrize("method", ["enroll_at_default", "into_aip"])
def test_existing_aip_members_are_swept_only_when_their_rate_rises(method: str) -> None:
    """Already in automatic increases: a sweep that changes nothing emits nothing."""
    with duckdb.connect() as conn:
        contributor_inputs(conn)
        conn.execute(
            """UPDATE active_workforce SET reenrollment_sweep_method = ?,
          reenrollment_sweep_decline_probability = 0""",
            [method],
        )
        conn.execute(
            "UPDATE previous_enrollment_state SET prior_aip_participant = TRUE"
        )
        swept = {
            row[0]
            for row in conn.execute(
                "SELECT employee_id FROM (" + contributor_sql() + ")"
            ).fetchall()
        }
    # Only enroll_at_default raises anyone (below the 6% default); into_aip
    # keeps rates, so members already in automatic increases are left alone.
    assert swept == ({"below_default"} if method == "enroll_at_default" else set())
