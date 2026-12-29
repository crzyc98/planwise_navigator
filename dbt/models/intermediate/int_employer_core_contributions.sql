{{ config(
    materialized='incremental',
    incremental_strategy='replace_simulation_year',
    on_schema_change='sync_all_columns',
    tags=['employer_contributions', 'core_contributions', 'mvp', 'BENEFIT_CALCULATION']
) }}

/*
  Employer Core Contributions Model - Enhanced with Configuration

  FIXED (Issue #009): Added support for service-based (graded by service) core contribution tiers.
  FIXED: Decoupled from deferral rate calculations to prevent auto-escalation from affecting core contributions.

  Calculates employer core (non-elective) contribution amounts
  based on configurable business rules:
  - Configurable contribution rate (default 2%) via simulation_config.yaml
  - Support for graded-by-service tiered rates (e.g., 0-9 years: 6%, 10+ years: 8%)
  - Enhanced eligibility criteria including minimum tenure requirements
  - Can be enabled/disabled via configuration
  - 0% for ineligible employees
  - Contribution-specific compensation basis derived from canonical workforce state
  - Audit trail field (applied_years_of_service) for compliance tracking

  Configuration driven via dbt variables:
  - employer_core_enabled: Master on/off switch
  - employer_core_status: 'none', 'flat', or 'graded_by_service'
  - employer_core_contribution_rate: Flat contribution rate (e.g., 0.02 for 2%)
  - employer_core_graded_schedule: List of service tiers with min_years, max_years, rate
  - core_minimum_tenure_years: Minimum years of service required
  - core_require_active_eoy: Must be active at year-end
  - core_minimum_hours: Minimum annual hours requirement

  Service Tier Logic:
  - When employer_core_status = 'graded_by_service', the model uses get_tiered_core_rate macro
  - Tiers are sorted descending by min_years for correct CASE evaluation
  - Uses [min, max) interval convention (min_years inclusive, max_years exclusive)
  - Rate is divided by 100 to convert from percentage (6.0) to decimal (0.06)
  - applied_years_of_service field provides audit trail for tier selection

  Workforce status, dates, tenure, age, and population are owned by
  int_workforce_state_accumulator. Core uses its actual earned compensation,
  prorated for hires and terminations and time-weighted across compensation events.
  The IRS-capped basis applies to both base and permitted-disparity contributions.
*/

{% set simulation_year = var('simulation_year', 2025) | int %}
{% set scenario_id = var('scenario_id', 'default') %}
{% set employer_core_enabled = var('employer_core_enabled', true) %}
{% set employer_core_contribution_rate = require_number(var('employer_core_contribution_rate', 0.02), 'employer_core_contribution_rate') %}
{% set employer_core_status = var('employer_core_status', 'flat') %}
{# #1430: a run-wide status of 'none' pays no core. enabled: false keeps its older handling. #}
{% set core_run_disabled = employer_core_status == 'none' %}
{% set core_run_pays = employer_core_enabled and not core_run_disabled %}
{% set employer_core_graded_schedule = var('employer_core_graded_schedule', []) %}
{% set employer_core_points_schedule = var('employer_core_points_schedule', []) %}
{% set employer_core_age_schedule = var('employer_core_age_schedule', []) %}
{% set employer_core_points_min_service_years = var('employer_core_points_min_service_years', none) %}
{% set employer_core_points_pre_service_rate = require_number(var('employer_core_points_pre_service_rate', none), 'employer_core_points_pre_service_rate', allow_none=true) %}
{% set applied_years_of_service_expr = 'COALESCE(snap.years_of_service, FLOOR(COALESCE(pop.current_tenure, 0))::INT)' %}
{% set employer_core_integration_enabled = var('employer_core_integration_enabled', false) %}
{% set employer_core_integration_level_mode = var('employer_core_integration_level_mode', 'ss_wage_base') %}
{% set employer_core_integration_level_value = require_number(var('employer_core_integration_level_value', none), 'employer_core_integration_level_value', allow_none=true) %}
{% set employer_core_integration_disparity_rate = require_number(var('employer_core_integration_disparity_rate', 0.0), 'employer_core_integration_disparity_rate') %}
{% set plan_design_parameters_config = var('plan_design_parameters', none) %}
{% set referenced_core_families = [] %}
{% if plan_design_parameters_config and not core_run_disabled %}
  {% for design_id, parameters in plan_design_parameters_config | dictsort %}
    {% set family = parameters['employer_core']['family'] %}
    {% if family not in referenced_core_families %}
      {% set _ = referenced_core_families.append(family) %}
    {% endif %}
  {% endfor %}
{% endif %}
{% set core_rate_expr %}
    {% if core_run_disabled %}
    0.00
    {% elif plan_design_parameters_config %}
    CASE
      {% for family in referenced_core_families %}
      WHEN pdp.core_formula_family = '{{ family }}' THEN {{ core_family_rate(family) }}
      {% endfor %}
      ELSE NULL
    END
    {% elif employer_core_status == 'age_banded' and employer_core_age_schedule | length > 0 %}
    {{ get_age_banded_core_rate('COALESCE(snap.age_as_of_december_31, 0)', employer_core_age_schedule, employer_core_contribution_rate) }}
    {% elif employer_core_status == 'points_based' and employer_core_points_schedule | length > 0 %}
    {% set points_rate_expr = get_points_based_match_rate('(FLOOR(COALESCE(snap.age_as_of_december_31, 0))::INT + FLOOR(' ~ applied_years_of_service_expr ~ ')::INT)', employer_core_points_schedule, employer_core_contribution_rate) %}
    {% if employer_core_points_min_service_years is not none and employer_core_points_pre_service_rate is not none %}
    -- #1222: flat pre-service rate until the service minimum, then the points band
    CASE
      WHEN {{ applied_years_of_service_expr }} < {{ employer_core_points_min_service_years | int }}
        THEN {{ employer_core_points_pre_service_rate / 100.0 }}
      ELSE {{ points_rate_expr }}
    END
    {% else %}
    {{ points_rate_expr }}
    {% endif %}
    {% elif employer_core_status == 'graded_by_service' and employer_core_graded_schedule | length > 0 %}
    {{ get_tiered_core_rate('COALESCE(snap.years_of_service, FLOOR(COALESCE(pop.current_tenure, 0))::INT)', employer_core_graded_schedule, employer_core_contribution_rate) }}
    {% else %}
    {{ employer_core_contribution_rate }}
    {% endif %}
{% endset %}

-- Read nested core config for termination exceptions, with flat var fallbacks
{% set employer_core_config = var('employer_core_contribution', {}) %}
{% set core_eligibility = employer_core_config.get('eligibility', {}) %}
{% set core_allow_terminated_new_hires = core_eligibility.get('allow_terminated_new_hires', var('core_allow_terminated_new_hires', false)) %}
{% set core_allow_experienced_terminations = core_eligibility.get('allow_experienced_terminations', var('core_allow_experienced_terminations', false)) %}
{% set core_require_active_eoy = core_eligibility.get('require_active_at_year_end', var('core_require_active_eoy', true)) %}

-- E026: IRS Section 401(a)(17) compensation limit for employer contributions
WITH irs_compensation_limits AS (
    SELECT
        limit_year,
        compensation_limit AS irs_401a17_limit,
        social_security_wage_base
    FROM {{ ref('config_irs_limits') }}
    WHERE limit_year = {{ simulation_year }}
),

{% if plan_design_parameters_config %}
plan_design_parameters AS (
    {{ get_plan_design_parameters(plan_design_parameters_config) }}
),
{% if 'graded_by_service' in referenced_core_families %}
plan_design_core_graded_schedule AS (
    {{ get_plan_design_core_graded_schedule(plan_design_parameters_config) }}
),
{% endif %}
{% if 'age_banded' in referenced_core_families %}
plan_design_core_age_schedule AS (
    {{ get_plan_design_core_age_schedule(plan_design_parameters_config) }}
),
{% endif %}
{% if 'points_based' in referenced_core_families %}
plan_design_core_points_schedule AS (
    {{ get_plan_design_core_points_schedule(plan_design_parameters_config) }}
),
{% endif %}
{% endif %}

population AS (
    SELECT
        workforce.employee_id,
        workforce.plan_design_id,
        workforce.simulation_year,
        workforce.prorated_annual_compensation,
        workforce.comp_periods,
        CASE
            WHEN workforce.detailed_status_code = 'experienced_termination'
                THEN 'active'
            ELSE workforce.employment_status
        END AS employment_status,
        workforce.current_tenure AS current_tenure,
        {{ age_at_year_end('workforce.employee_birth_date', 'workforce.current_age', simulation_year) }} AS age_as_of_december_31,
        workforce.detailed_status_code,
        workforce.termination_date::DATE AS termination_date
    FROM {{ ref('int_workforce_state_accumulator') }} workforce
    WHERE workforce.scenario_id = '{{ scenario_id }}'
      AND workforce.simulation_year = {{ simulation_year }}
      AND workforce.employee_id IS NOT NULL
),

eligibility_check AS (
    -- Get eligibility status for all employees
    SELECT
        employee_id,
        plan_design_id,
        simulation_year,
        eligible_for_core,
        eligible_for_contributions,
        annual_hours_worked,
        core_entry_date,
        COALESCE(core_entry_proration_factor, 1.0) AS core_entry_proration_factor
    FROM {{ ref('int_employer_eligibility') }}
    WHERE simulation_year = {{ simulation_year }}
        AND employee_id IS NOT NULL
),

-- Termination flags for the year (to defensively prevent leakage)
termination_flags AS (
    SELECT
        employee_id,
        plan_design_id,
        detailed_status_code = 'new_hire_termination'
            AS has_new_hire_termination,
        detailed_status_code = 'experienced_termination'
            AS has_experienced_termination
    FROM population
),

-- Snapshot-derived status flags to align with final classification
-- Extended to include years_of_service for service-based core contribution tiers
snapshot_flags AS (
    SELECT
        employee_id,
        plan_design_id,
        detailed_status_code,
        FLOOR(COALESCE(current_tenure, 0))::INT AS years_of_service,
        age_as_of_december_31
    FROM population
),

-- E026: Added IRS 401(a)(17) compensation limit enforcement
integration_basis AS (
SELECT
    pop.employee_id,
    pop.plan_design_id,
    pop.simulation_year,
    -- Actual earned compensation from canonical workforce state; for mid-year
    -- entrants with proration enabled, intersect compensation segments with
    -- [core_entry_date, Dec 31] to preserve exact raise/promotion timing.
    CASE
        WHEN COALESCE(elig.core_entry_proration_factor, 1.0) < 1.0
         AND elig.core_entry_date IS NOT NULL
         AND pop.comp_periods IS NOT NULL
        THEN ROUND(
            COALESCE(
                LIST_SUM(
                    LIST_TRANSFORM(
                        pop.comp_periods,
                        lambda seg: CASE
                            WHEN seg.e >= elig.core_entry_date AND seg.sal > 0
                            THEN seg.sal * (DATEDIFF('day', GREATEST(seg.s, elig.core_entry_date), seg.e) + 1)
                                / DATEDIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1))::DOUBLE
                            ELSE 0.0
                        END
                    )
                ),
                0.0
            ),
            2
        )
        WHEN COALESCE(elig.core_entry_proration_factor, 1.0) < 1.0
        THEN ROUND(pop.prorated_annual_compensation * elig.core_entry_proration_factor, 2)
        ELSE pop.prorated_annual_compensation
    END AS eligible_compensation,
    pop.employment_status AS employment_status,
    elig.eligible_for_core,
    elig.annual_hours_worked,
    -- E026: IRS 401(a)(17) limit for audit trail
    lim.irs_401a17_limit,
    -- E026: Track if 401(a)(17) limit was applied
    (
        CASE
            WHEN COALESCE(elig.core_entry_proration_factor, 1.0) < 1.0
             AND elig.core_entry_date IS NOT NULL
             AND pop.comp_periods IS NOT NULL
            THEN ROUND(
                COALESCE(
                    LIST_SUM(
                        LIST_TRANSFORM(
                            pop.comp_periods,
                            lambda seg: CASE
                                WHEN seg.e >= elig.core_entry_date AND seg.sal > 0
                                THEN seg.sal * (DATEDIFF('day', GREATEST(seg.s, elig.core_entry_date), seg.e) + 1)
                                    / DATEDIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1))::DOUBLE
                                ELSE 0.0
                            END
                        )
                    ),
                    0.0
                ),
                2
            )
            WHEN COALESCE(elig.core_entry_proration_factor, 1.0) < 1.0
            THEN ROUND(pop.prorated_annual_compensation * elig.core_entry_proration_factor, 2)
            ELSE pop.prorated_annual_compensation
        END
    ) > lim.irs_401a17_limit AS irs_401a17_limit_applied,
    lim.social_security_wage_base AS ss_wage_base,
    LEAST(
        CASE
            WHEN COALESCE(elig.core_entry_proration_factor, 1.0) < 1.0
             AND elig.core_entry_date IS NOT NULL
             AND pop.comp_periods IS NOT NULL
            THEN ROUND(
                COALESCE(
                    LIST_SUM(
                        LIST_TRANSFORM(
                            pop.comp_periods,
                            lambda seg: CASE
                                WHEN seg.e >= elig.core_entry_date AND seg.sal > 0
                                THEN seg.sal * (DATEDIFF('day', GREATEST(seg.s, elig.core_entry_date), seg.e) + 1)
                                    / DATEDIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1))::DOUBLE
                                ELSE 0.0
                            END
                        )
                    ),
                    0.0
                ),
                2
            )
            WHEN COALESCE(elig.core_entry_proration_factor, 1.0) < 1.0
            THEN ROUND(pop.prorated_annual_compensation * elig.core_entry_proration_factor, 2)
            ELSE pop.prorated_annual_compensation
        END,
        lim.irs_401a17_limit
    ) AS recognized_compensation,

    -- Core contribution calculation
    -- Configurable rate for eligible employees
    -- E026: Apply 401(a)(17) cap to compensation used in calculation
    CASE
        WHEN {{ core_run_pays }}
            AND COALESCE(elig.eligible_for_core, FALSE) = TRUE
            AND pop.prorated_annual_compensation > 0
            -- Enforce EOY active unless exceptions are allowed
            AND (
                {% if core_require_active_eoy %}
                    pop.employment_status = 'active'
                    OR (
                        (COALESCE(term.has_new_hire_termination, FALSE) AND ({{ 'true' if core_allow_terminated_new_hires else 'false' }}))
                        OR (COALESCE(term.has_experienced_termination, FALSE) AND ({{ 'true' if core_allow_experienced_terminations else 'false' }}))
                    )
                {% else %}
                    TRUE
                {% endif %}
            )
            -- Defensive guardrails: disallow terminations unless explicitly enabled
            -- STRENGTHENED: Ensure new hire terminations are properly excluded when not allowed
            AND (
                (COALESCE(term.has_new_hire_termination, FALSE) = FALSE OR ({{ 'true' if core_allow_terminated_new_hires else 'false' }}))
            )
            AND (
                (COALESCE(term.has_experienced_termination, FALSE) = FALSE OR ({{ 'true' if core_allow_experienced_terminations else 'false' }}))
            )
            AND (
                -- Align with snapshot classification when available
                COALESCE(snap.detailed_status_code NOT IN ('experienced_termination', 'new_hire_termination'), TRUE)
                OR (
                    (snap.detailed_status_code = 'new_hire_termination' AND ({{ 'true' if core_allow_terminated_new_hires else 'false' }}))
                    OR (snap.detailed_status_code = 'experienced_termination' AND ({{ 'true' if core_allow_experienced_terminations else 'false' }}))
                )
            )
        THEN ROUND(
            -- E026: Use LEAST(compensation, 401a17_limit) to cap at IRS limit
            LEAST(
                CASE
                    WHEN COALESCE(elig.core_entry_proration_factor, 1.0) < 1.0
                     AND elig.core_entry_date IS NOT NULL
                     AND pop.comp_periods IS NOT NULL
                    THEN ROUND(
                        COALESCE(
                            LIST_SUM(
                                LIST_TRANSFORM(
                                    pop.comp_periods,
                                    lambda seg: CASE
                                        WHEN seg.e >= elig.core_entry_date AND seg.sal > 0
                                        THEN seg.sal * (DATEDIFF('day', GREATEST(seg.s, elig.core_entry_date), seg.e) + 1)
                                            / DATEDIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1))::DOUBLE
                                        ELSE 0.0
                                    END
                                )
                            ),
                            0.0
                        ),
                        2
                    )
                    WHEN COALESCE(elig.core_entry_proration_factor, 1.0) < 1.0
                    THEN ROUND(pop.prorated_annual_compensation * elig.core_entry_proration_factor, 2)
                    ELSE pop.prorated_annual_compensation
                END,
                lim.irs_401a17_limit
            ) *
            {{ core_rate_expr }}
        , 2)
        ELSE 0.00
    END AS employer_core_amount,

    -- Contribution rate for reference
    CASE
        WHEN {{ core_run_pays }}
             AND COALESCE(elig.eligible_for_core, FALSE) = TRUE
             AND (
                {% if core_require_active_eoy %}
                    pop.employment_status = 'active'
                    OR (
                        (COALESCE(term.has_new_hire_termination, FALSE) AND ({{ 'true' if core_allow_terminated_new_hires else 'false' }}))
                        OR (COALESCE(term.has_experienced_termination, FALSE) AND ({{ 'true' if core_allow_experienced_terminations else 'false' }}))
                    )
                {% else %}
                    TRUE
                {% endif %}
             )
             AND (COALESCE(term.has_new_hire_termination, FALSE) = FALSE OR ({{ 'true' if core_allow_terminated_new_hires else 'false' }}))
             AND (COALESCE(term.has_experienced_termination, FALSE) = FALSE OR ({{ 'true' if core_allow_experienced_terminations else 'false' }}))
             AND (
                COALESCE(snap.detailed_status_code NOT IN ('experienced_termination', 'new_hire_termination'), TRUE)
                OR (
                    (snap.detailed_status_code = 'new_hire_termination' AND ({{ 'true' if core_allow_terminated_new_hires else 'false' }}))
                    OR (snap.detailed_status_code = 'experienced_termination' AND ({{ 'true' if core_allow_experienced_terminations else 'false' }}))
                )
             )
        THEN
            {{ core_rate_expr }}
        ELSE 0.00
    END AS core_contribution_rate,

    -- Metadata
    CASE
        WHEN {{ core_run_pays }}{% if plan_design_parameters_config %} AND pdp.core_formula_family <> 'none'{% endif %} THEN 'configurable_rate'
        ELSE 'disabled'
    END AS contribution_method,
    {% if plan_design_parameters_config %}
    pdp.employer_core_contribution_rate AS standard_core_rate,
    {% else %}
    {{ employer_core_contribution_rate }} AS standard_core_rate,
    {% endif %}
    -- Audit trail: years of service used for tier lookup
    {{ applied_years_of_service_expr }} AS applied_years_of_service,
    CURRENT_TIMESTAMP AS created_at,
    '{{ var("scenario_id", "default") }}' AS scenario_id,
    '{{ var("parameter_scenario_id", "default") }}' AS parameter_scenario_id
    {% if plan_design_parameters_config %}
    ,
    pdp.core_formula_family,
    pdp.core_integration_enabled,
    pdp.core_integration_level_mode,
    pdp.core_integration_level_value,
    pdp.core_integration_disparity_rate,
    CASE
      WHEN NOT COALESCE(elig.eligible_for_core, FALSE) THEN 'ineligible'
      WHEN pdp.core_formula_family = 'none' THEN 'none'
      WHEN pdp.core_formula_family = 'flat' THEN 'flat'
      {% if 'points_based' in referenced_core_families %}
      -- No points band matched: leave 'default' so the guard still rejects a gap.
      WHEN pdp.core_formula_family = 'points_based' AND core_points.rate IS NULL THEN 'default'
      WHEN pdp.core_formula_family = 'points_based'
        AND {{ applied_years_of_service_expr }} < pdp.core_points_min_service_years
        THEN 'points_service_minimum'
      {% endif %}
      WHEN {{ core_rate_expr }} IS NOT NULL THEN 'band'
      ELSE 'default'
    END::VARCHAR AS core_rate_source,
    CASE WHEN pdp.core_formula_family IN ('flat', 'none') THEN 1 ELSE
      COUNT(*) OVER (
        PARTITION BY pop.employee_id, pop.plan_design_id, pop.simulation_year
      )
    END::INTEGER AS band_match_count
    {% endif %}

FROM population pop
-- E026: CROSS JOIN is safe here because irs_compensation_limits CTE filters to a single
-- simulation_year, guaranteeing exactly one row. This provides the 401(a)(17) limit constant.
CROSS JOIN irs_compensation_limits lim
LEFT JOIN eligibility_check elig
    ON pop.employee_id = elig.employee_id
    AND pop.plan_design_id = elig.plan_design_id
    AND pop.simulation_year = elig.simulation_year
LEFT JOIN termination_flags term
    ON pop.employee_id = term.employee_id
    AND pop.plan_design_id = term.plan_design_id
LEFT JOIN snapshot_flags snap
    ON pop.employee_id = snap.employee_id
    AND pop.plan_design_id = snap.plan_design_id
{% if plan_design_parameters_config %}
INNER JOIN plan_design_parameters pdp
    ON pop.plan_design_id = pdp.plan_design_id
{% if 'graded_by_service' in referenced_core_families %}
LEFT JOIN plan_design_core_graded_schedule core_graded
    ON pop.plan_design_id = core_graded.plan_design_id
    AND pdp.core_formula_family = 'graded_by_service'
    AND COALESCE(snap.years_of_service, FLOOR(COALESCE(pop.current_tenure, 0))::INT)
        >= core_graded.min_years
    AND (
        core_graded.max_years IS NULL
        OR COALESCE(snap.years_of_service, FLOOR(COALESCE(pop.current_tenure, 0))::INT)
            < core_graded.max_years
    )
{% endif %}
{% if 'age_banded' in referenced_core_families %}
LEFT JOIN plan_design_core_age_schedule core_age
    ON pop.plan_design_id = core_age.plan_design_id
    AND pdp.core_formula_family = 'age_banded'
    AND COALESCE(snap.age_as_of_december_31, 0) >= core_age.min_age
    AND (core_age.max_age IS NULL OR COALESCE(snap.age_as_of_december_31, 0) < core_age.max_age)
{% endif %}
{% if 'points_based' in referenced_core_families %}
LEFT JOIN plan_design_core_points_schedule core_points
    ON pop.plan_design_id = core_points.plan_design_id
    AND pdp.core_formula_family = 'points_based'
    AND (FLOOR(COALESCE(snap.age_as_of_december_31, 0))::INT
      + FLOOR(COALESCE(snap.years_of_service, pop.current_tenure, 0))::INT)
      >= core_points.min_points
    AND (core_points.max_points IS NULL OR
      (FLOOR(COALESCE(snap.age_as_of_december_31, 0))::INT
       + FLOOR(COALESCE(snap.years_of_service, pop.current_tenure, 0))::INT)
      < core_points.max_points)
{% endif %}
{% endif %}
),

duplicate_rows AS (
    SELECT
        employee_id,
        plan_design_id,
        simulation_year,
        COUNT(*) AS row_count
    FROM integration_basis
    GROUP BY employee_id, plan_design_id, simulation_year
    HAVING COUNT(*) > 1
),

first_duplicate AS (
    SELECT employee_id, plan_design_id, simulation_year, row_count
    FROM duplicate_rows
    ORDER BY employee_id, plan_design_id, simulation_year
    LIMIT 1
),

duplicate_row_guard AS (
    SELECT CASE WHEN COUNT(*) = 0 THEN 1 ELSE CAST(
      'invocation_id={{ invocation_id }}; duplicate employer core rows; '
      || 'employee_id=' || MIN(employee_id)
      || '; plan_design_id=' || COALESCE(MIN(plan_design_id), '<null>')
      || '; simulation_year=' || MIN(simulation_year)::VARCHAR
      || '; row_count=' || MIN(row_count)::VARCHAR
      || '; expected one int_employer_core_contributions row per employee, design, and year'
      AS INTEGER) END AS guard_ok
    FROM first_duplicate
),

validated_integration_basis AS (
    SELECT basis.*
    FROM integration_basis basis
    CROSS JOIN duplicate_row_guard
    WHERE duplicate_row_guard.guard_ok = 1
)

{% if plan_design_parameters_config %}
,
multi_design_formula_guard AS (
    SELECT CASE WHEN COUNT(*) = 0 THEN 1 ELSE CAST(
      'invocation_id={{ invocation_id }}; core side formula resolution failed; '
      || 'employee_id=' || MIN(employee_id)
      || '; plan_design_id=' || MIN(plan_design_id)
      || '; simulation_year=' || MIN(simulation_year)::VARCHAR
      || '; core_formula_family=' || MIN(core_formula_family)
      || '; band_match_count=' || MIN(band_match_count)::VARCHAR
      || '; core_rate_source=' || MIN(core_rate_source)
      || '; correct employer_core.' || MIN(CASE core_formula_family
           WHEN 'graded_by_service' THEN 'graded_schedule'
           WHEN 'points_based' THEN 'points_schedule'
           ELSE 'age_schedule' END)
      AS INTEGER) END AS guard_ok
    FROM validated_integration_basis
    WHERE eligible_for_core
      AND core_formula_family NOT IN ('flat', 'none')
      AND (core_rate_source = 'default' OR band_match_count <> 1)
),
integration_level_resolution AS (
    SELECT
      basis.*,
      CASE WHEN {{ not core_run_disabled }} AND basis.core_integration_enabled AND basis.core_formula_family <> 'none' THEN
        CASE
          WHEN basis.core_integration_level_mode IN ('explicit', 'fixed_dollar')
            THEN basis.core_integration_level_value
          WHEN basis.core_integration_level_mode = 'percent_of_ss_wage_base'
            THEN ROUND(basis.ss_wage_base * basis.core_integration_level_value / 100.0)
          ELSE basis.ss_wage_base
        END
      ELSE NULL END::INTEGER AS integration_level_applied
    FROM validated_integration_basis basis
    CROSS JOIN multi_design_formula_guard
    WHERE multi_design_formula_guard.guard_ok = 1
),
integration_components AS (
    SELECT
      basis.*,
      CASE WHEN basis.core_integration_enabled THEN GREATEST(
        0, CASE WHEN basis.core_contribution_rate > 0
                THEN basis.recognized_compensation ELSE 0 END
           - basis.integration_level_applied
      ) ELSE 0.00 END AS excess_compensation,
      ROUND(basis.core_contribution_rate *
        CASE WHEN basis.core_contribution_rate > 0
             THEN basis.recognized_compensation ELSE 0 END, 2) AS base_core_amount,
      CASE WHEN basis.core_integration_enabled THEN ROUND(
        basis.core_integration_disparity_rate * GREATEST(
          0, CASE WHEN basis.core_contribution_rate > 0
                  THEN basis.recognized_compensation ELSE 0 END
             - basis.integration_level_applied
        ), 2) ELSE 0.00 END AS disparity_core_amount
    FROM integration_level_resolution basis
)
{% elif employer_core_integration_enabled %}
,
integration_components AS (
    SELECT
        basis.*,
        {{ get_integrated_core_amounts(
            "CASE WHEN basis.core_contribution_rate > 0 THEN basis.recognized_compensation ELSE 0 END",
            "basis.ss_wage_base",
            "basis.core_contribution_rate",
            employer_core_integration_level_mode,
            employer_core_integration_level_value if employer_core_integration_level_value is not none else 0,
            employer_core_integration_disparity_rate
        ) }}
    FROM validated_integration_basis basis
)
{% endif %}

SELECT
    employee_id,
    simulation_year,
    eligible_compensation,
    employment_status,
    eligible_for_core,
    annual_hours_worked,
    {% if plan_design_parameters_config or employer_core_integration_enabled %}
    base_core_amount + disparity_core_amount AS employer_core_amount,
    {% else %}
    employer_core_amount,
    {% endif %}
    core_contribution_rate,
    contribution_method,
    standard_core_rate,
    applied_years_of_service,
    -- E026: IRS 401(a)(17) compliance fields
    irs_401a17_limit,
    irs_401a17_limit_applied,
    ss_wage_base,
    {% if plan_design_parameters_config or employer_core_integration_enabled %}
    integration_level_applied,
    excess_compensation,
    base_core_amount,
    disparity_core_amount,
    {% else %}
    NULL::INTEGER AS integration_level_applied,
    0.00 AS excess_compensation,
    employer_core_amount AS base_core_amount,
    0.00 AS disparity_core_amount,
    {% endif %}
    created_at,
    scenario_id,
    parameter_scenario_id,
    plan_design_id
FROM {% if plan_design_parameters_config or employer_core_integration_enabled %}integration_components{% else %}validated_integration_basis{% endif %}
