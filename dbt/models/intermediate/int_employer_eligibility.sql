{{ config(
    materialized='incremental',
    incremental_strategy='replace_simulation_year',
    on_schema_change='sync_all_columns',
    tags=['employer_contributions', 'eligibility', 'BENEFIT_CALCULATION']
) }}

/*
  Employer Contribution Eligibility Model - Story S039-01
  Enhanced with Epic E058: Employer Match Eligibility Configuration

  Determines eligibility for employer contributions (both match and core)
  with sophisticated business rules:
  - Prorated hours calculation based on actual employment periods
  - Configurable tenure, hours, and employment status requirements
  - Support for new hire and termination exceptions
  - Independent configuration for match vs core eligibility

  Epic E058 Phase 1 Changes:
  - Added sophisticated match eligibility logic with backward compatibility
  - Configurable parameters via employer_match.eligibility in simulation_config.yaml
  - Backward compatibility toggle (apply_eligibility: false by default)
  - Match eligibility reason codes for auditability
  - Independent from core eligibility configuration

  Key Features:
  - Backward compatibility: When apply_eligibility=false, uses simple active+1000 hours rule
  - Hire-date cutoff (#1425): eligibility.hired_on_or_after, when set, applies in both modes
  - Sophisticated eligibility: When apply_eligibility=true, applies configurable rules
  - Audit trail: match_eligibility_reason provides detailed reason codes
  - Metadata: All configuration parameters included for transparency
*/

{% set simulation_year = var('simulation_year', 2025) | int %}
{% set scenario_id = var('scenario_id', 'default') %}

-- Read employer core contribution config from nested structure
{% set employer_core_config = var('employer_core_contribution', {}) %}
{% set core_eligibility = employer_core_config.get('eligibility', {}) %}

-- Extract core eligibility parameters with defaults
{% set core_minimum_tenure_years = core_eligibility.get('minimum_tenure_years', 1) | int %}
{% set core_require_active_eoy = core_eligibility.get('require_active_at_year_end', true) %}
{% set core_minimum_hours = core_eligibility.get('minimum_hours_annual', 1000) | int %}
{# E047: Default allow_new_hires to false when tenure requirement exists #}
{% set core_allow_new_hires_raw = core_eligibility.get('allow_new_hires', none) %}
{% if core_allow_new_hires_raw is none %}
    {% set core_allow_new_hires = (core_minimum_tenure_years == 0) %}
{% else %}
    {% set core_allow_new_hires = core_allow_new_hires_raw %}
{% endif %}
{% set core_allow_terminated_new_hires = core_eligibility.get('allow_terminated_new_hires', false) %}
{% set core_allow_experienced_terminations = core_eligibility.get('allow_experienced_terminations', false) %}
{% set core_hired_on_or_after = require_optional_iso_date(
    core_eligibility.get('hired_on_or_after', none),
    'employer_core_contribution.eligibility.hired_on_or_after'
) %}
{% set core_waiting_period_months = core_eligibility.get('waiting_period_months', 0) | int %}
{% set core_minimum_age = core_eligibility.get('minimum_age', none) %}
{% set core_minimum_age_months = ((core_minimum_age | float) * 12) | round | int if core_minimum_age is not none else none %}
{% set core_entry_hours_threshold = core_eligibility.get('entry_hours_threshold', 0) | int %}
{% set core_entry_hours_period = core_eligibility.get('entry_hours_period', 'annual') %}
{% set core_entry_date_frequency = core_eligibility.get('entry_date_frequency', 'immediate') %}
{% set core_prorate_comp_from_entry_date = core_eligibility.get('prorate_comp_from_entry_date', true) %}
{% set core_has_entry_gate = (
    core_waiting_period_months > 0
    or core_minimum_age_months is not none
    or core_entry_hours_threshold > 0
    or core_entry_date_frequency != 'immediate'
) %}

-- Epic E058: Read employer match eligibility configuration
{% set employer_match_config = var('employer_match', {}) %}
{% set match_apply_eligibility = employer_match_config.get('apply_eligibility', false) %}
{% set match_eligibility = employer_match_config.get('eligibility', {}) %}

-- Extract match eligibility parameters with defaults
{% set match_minimum_tenure_years = match_eligibility.get('minimum_tenure_years', 0) | int %}
{% set match_require_active_eoy = match_eligibility.get('require_active_at_year_end', true) %}
{% set match_minimum_hours = match_eligibility.get('minimum_hours_annual', 1000) | int %}
{# E047: Default allow_new_hires to false when tenure requirement exists #}
{% set match_allow_new_hires_raw = match_eligibility.get('allow_new_hires', none) %}
{% if match_allow_new_hires_raw is none %}
    {% set match_allow_new_hires = (match_minimum_tenure_years == 0) %}
{% else %}
    {% set match_allow_new_hires = match_allow_new_hires_raw %}
{% endif %}
{% set match_allow_terminated_new_hires = match_eligibility.get('allow_terminated_new_hires', false) %}
{% set match_allow_experienced_terminations = match_eligibility.get('allow_experienced_terminations', false) %}
{% set match_hired_on_or_after = require_optional_iso_date(
    match_eligibility.get('hired_on_or_after', none),
    'employer_match.eligibility.hired_on_or_after'
) %}
{% set match_waiting_period_months = match_eligibility.get('waiting_period_months', 0) | int %}
{% set match_minimum_age = match_eligibility.get('minimum_age', none) %}
{% set match_minimum_age_months = ((match_minimum_age | float) * 12) | round | int if match_minimum_age is not none else none %}
{% set match_entry_hours_threshold = match_eligibility.get('entry_hours_threshold', 0) | int %}
{% set match_entry_hours_period = match_eligibility.get('entry_hours_period', 'annual') %}
{% set match_entry_date_frequency = match_eligibility.get('entry_date_frequency', 'immediate') %}
{% set match_prorate_comp_from_entry_date = match_eligibility.get('prorate_comp_from_entry_date', true) %}
{% set match_has_entry_gate = (
    match_waiting_period_months > 0
    or match_minimum_age_months is not none
    or match_entry_hours_threshold > 0
    or match_entry_date_frequency != 'immediate'
) %}

{# #1430: a run-wide status of 'none' excludes everyone; otherwise any design
   with family == 'none' is excluded. The older enabled: false switches zero the
   amount downstream and leave these flags as they were. #}
{% set core_run_disabled = var('employer_core_status', 'flat') == 'none' %}
{% set match_run_disabled = var('employer_match_status', 'deferral_based') == 'none' %}

{% set plan_design_parameters_config = var('plan_design_parameters', none) %}
{% set core_excluded_designs = [] %}
{% set match_excluded_designs = [] %}
{% if plan_design_parameters_config %}
    {% for design_id, parameters in plan_design_parameters_config | dictsort %}
        {% if parameters['employer_core'].get('family', 'flat') == 'none' %}
            {% do core_excluded_designs.append(design_id | replace("'", "''")) %}
        {% endif %}
        {% if parameters['match'].get('family', 'deferral_based') == 'none' %}
            {% do match_excluded_designs.append(design_id | replace("'", "''")) %}
        {% endif %}
    {% endfor %}
{% endif %}

{#- #1329: members of acquisitions joining this year with a full-year hours
    credit meet the match and core hours rule. Without any, the hours test
    renders as before. -#}
{% set hours_credited = [] %}
{% for item in acquisitions_where('join_year_hours_credit', 'full_year', 'none') %}
    {% if ((item['effective_date'] | string)[:4] | int) == simulation_year %}
        {% do hours_credited.append(item['id']) %}
    {% endif %}
{% endfor %}
{% if hours_credited %}
    {% set meets_match_hours = '(annual_hours_worked_int >= ' ~ match_minimum_hours ~ ' OR join_year_hours_credited)' %}
    {% set meets_core_hours = '(annual_hours_worked_int >= ' ~ core_minimum_hours ~ ' OR join_year_hours_credited)' %}
    {% set meets_simple_hours = '(annual_hours_worked_int >= 1000 OR join_year_hours_credited)' %}
{% else %}
    {% set meets_match_hours = 'annual_hours_worked_int >= ' ~ match_minimum_hours %}
    {% set meets_core_hours = 'annual_hours_worked_int >= ' ~ core_minimum_hours %}
    {% set meets_simple_hours = 'annual_hours_worked_int >= 1000' %}
{% endif %}

-- Eligibility consumes canonical end-of-year workforce state. It no longer
-- reconstructs workforce status, tenure, scheduling, or event dates independently.
WITH hours_calculation AS (
    SELECT
        workforce.employee_id,
        workforce.plan_design_id,
    {{ simulation_year }} AS simulation_year,
    -- Exact current-year completed service from the authoritative accumulator.
    workforce.current_tenure AS current_tenure,
    workforce.employee_birth_date,
    workforce.employee_hire_date,
    workforce.termination_date,
    workforce.detailed_status_code = 'new_hire_termination'
        AS has_new_hire_termination,
    workforce.detailed_status_code = 'experienced_termination'
        AS has_experienced_termination,
    workforce.scheduled_hours_per_week,
    COALESCE(
        workforce.scheduled_annual_hours,
        COALESCE(CAST(workforce.scheduled_hours_per_week AS DOUBLE), 40.0) * 52.0
    ) AS full_year_hours,
    workforce.census_hours_worked,
    workforce.census_year,

    -- Identify new hires within the simulation year
    EXTRACT(YEAR FROM workforce.employee_hire_date) = {{ simulation_year }}
        AS is_new_hire_this_year,

    workforce.employment_status AS employment_status_eoy,

    {% if hours_credited %}
    -- COALESCE: acquisition_id is NULL for everyone else, which must read FALSE
    COALESCE(
        workforce.acquisition_id IN ('{{ hours_credited | join("', '") }}'),
        FALSE
    ) AS join_year_hours_credited,
    {% else %}
    FALSE AS join_year_hours_credited,
    {% endif %}

    -- Calculate prorated annual hours based on actual employment period using
    -- full-precision annualized hours and exact simulation-year calendar days.
    CASE
        WHEN EXTRACT(YEAR FROM workforce.employee_hire_date) = {{ simulation_year }}
             AND (
               workforce.termination_date IS NULL
               OR workforce.detailed_status_code = 'new_hire_termination'
             ) THEN
            GREATEST(0,
                DATEDIFF('day',
                    workforce.employee_hire_date::DATE,
                    '{{ simulation_year }}-12-31'::DATE
                ) + 1
            ) * (
                COALESCE(
                    workforce.scheduled_annual_hours,
                    COALESCE(CAST(workforce.scheduled_hours_per_week AS DOUBLE), 40.0) * 52.0
                ) / DATEDIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1))::DOUBLE
            )

        WHEN workforce.termination_date IS NOT NULL
             AND workforce.termination_date::DATE <= '{{ simulation_year }}-12-31'::DATE THEN
            GREATEST(0,
                DATEDIFF('day',
                    GREATEST(
                        COALESCE(workforce.employee_hire_date::DATE, '{{ simulation_year }}-01-01'::DATE),
                        '{{ simulation_year }}-01-01'::DATE
                    ),
                    workforce.termination_date::DATE
                ) + 1
            ) * (
                COALESCE(
                    workforce.scheduled_annual_hours,
                    COALESCE(CAST(workforce.scheduled_hours_per_week AS DOUBLE), 40.0) * 52.0
                ) / DATEDIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1))::DOUBLE
            )

        ELSE COALESCE(
            workforce.scheduled_annual_hours,
            COALESCE(CAST(workforce.scheduled_hours_per_week AS DOUBLE), 40.0) * 52.0
        )
    END AS annual_hours_worked
FROM {{ ref('int_workforce_state_accumulator') }} workforce
WHERE workforce.scenario_id = '{{ scenario_id }}'
  AND workforce.simulation_year = {{ simulation_year }}
  AND workforce.employee_id IS NOT NULL
),

entry_qualification AS (
    SELECT
        hc.*,
        -- Authoritative integer annual hours used for BOTH threshold comparisons
        -- and output display so eligibility reasons and annual_hours_worked never disagree.
        CAST(FLOOR(hc.annual_hours_worked + 1e-9) AS INTEGER) AS annual_hours_worked_int,
        GREATEST(
            COALESCE(CAST(hc.employee_hire_date AS DATE), '{{ simulation_year }}-01-01'::DATE),
            '{{ simulation_year }}-01-01'::DATE
        ) AS active_start_date,
        LEAST(
            COALESCE(CAST(hc.termination_date AS DATE), '{{ simulation_year }}-12-31'::DATE),
            '{{ simulation_year }}-12-31'::DATE
        ) AS active_end_date,
        {% if core_has_entry_gate %}
        CASE
            WHEN hc.employee_hire_date IS NULL THEN NULL::DATE
            {% if core_waiting_period_months > 0 %}
            ELSE CAST(CAST(hc.employee_hire_date AS DATE) + INTERVAL ({{ core_waiting_period_months }}) MONTH AS DATE)
            {% else %}
            ELSE CAST(hc.employee_hire_date AS DATE)
            {% endif %}
        END AS core_service_qual_date,
        {% if core_minimum_age_months is not none %}
        CASE
            WHEN hc.employee_birth_date IS NULL THEN NULL::DATE
            ELSE CAST(CAST(hc.employee_birth_date AS DATE) + INTERVAL ({{ core_minimum_age_months }}) MONTH AS DATE)
        END AS core_age_qual_date,
        {% else %}
        CAST(hc.employee_hire_date AS DATE) AS core_age_qual_date,
        {% endif %}
        CASE
            WHEN hc.employee_hire_date IS NULL THEN NULL::DATE
            {% if core_entry_hours_threshold > 0 %}
            WHEN hc.census_hours_worked IS NOT NULL
             AND hc.census_year IS NOT NULL
             AND hc.census_hours_worked >= {{ core_entry_hours_threshold }} THEN
                CASE
                    WHEN hc.full_year_hours > 0
                     AND ({{ 'FALSE' if core_entry_hours_period == 'cumulative' else 'TRUE' }} = FALSE OR hc.full_year_hours >= {{ core_entry_hours_threshold }})
                    THEN LEAST(
                        MAKE_DATE(hc.census_year, 12, 31),
                        CAST(
                            CAST(hc.employee_hire_date AS DATE)
                            + INTERVAL (CAST(CEIL({{ core_entry_hours_threshold }} / (hc.full_year_hours / DATEDIFF('day', MAKE_DATE(YEAR(CAST(hc.employee_hire_date AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST(hc.employee_hire_date AS DATE)) + 1, 1, 1))::DOUBLE)) AS INTEGER)) DAY
                            AS DATE
                        )
                    )
                    ELSE MAKE_DATE(hc.census_year, 12, 31)
                END
            WHEN hc.full_year_hours <= 0 THEN NULL::DATE
            {% if core_entry_hours_period == 'annual' %}
            WHEN (hc.full_year_hours + 1e-9) < {{ core_entry_hours_threshold }} THEN NULL::DATE
            {% endif %}
            ELSE CAST(
                CAST(hc.employee_hire_date AS DATE)
                + INTERVAL (CAST(CEIL({{ core_entry_hours_threshold }} / (hc.full_year_hours / DATEDIFF('day', MAKE_DATE(YEAR(CAST(hc.employee_hire_date AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST(hc.employee_hire_date AS DATE)) + 1, 1, 1))::DOUBLE)) AS INTEGER)) DAY
                AS DATE
            )
            {% else %}
            ELSE CAST(hc.employee_hire_date AS DATE)
            {% endif %}
        END AS core_hours_qual_date,
        {% else %}
        NULL::DATE AS core_service_qual_date,
        NULL::DATE AS core_age_qual_date,
        NULL::DATE AS core_hours_qual_date,
        {% endif %}
        {% if match_has_entry_gate %}
        CASE
            WHEN hc.employee_hire_date IS NULL THEN NULL::DATE
            {% if match_waiting_period_months > 0 %}
            ELSE CAST(CAST(hc.employee_hire_date AS DATE) + INTERVAL ({{ match_waiting_period_months }}) MONTH AS DATE)
            {% else %}
            ELSE CAST(hc.employee_hire_date AS DATE)
            {% endif %}
        END AS match_service_qual_date,
        {% if match_minimum_age_months is not none %}
        CASE
            WHEN hc.employee_birth_date IS NULL THEN NULL::DATE
            ELSE CAST(CAST(hc.employee_birth_date AS DATE) + INTERVAL ({{ match_minimum_age_months }}) MONTH AS DATE)
        END AS match_age_qual_date,
        {% else %}
        CAST(hc.employee_hire_date AS DATE) AS match_age_qual_date,
        {% endif %}
        CASE
            WHEN hc.employee_hire_date IS NULL THEN NULL::DATE
            {% if match_entry_hours_threshold > 0 %}
            WHEN hc.census_hours_worked IS NOT NULL
             AND hc.census_year IS NOT NULL
             AND hc.census_hours_worked >= {{ match_entry_hours_threshold }} THEN
                CASE
                    WHEN hc.full_year_hours > 0
                     AND ({{ 'FALSE' if match_entry_hours_period == 'cumulative' else 'TRUE' }} = FALSE OR hc.full_year_hours >= {{ match_entry_hours_threshold }})
                    THEN LEAST(
                        MAKE_DATE(hc.census_year, 12, 31),
                        CAST(
                            CAST(hc.employee_hire_date AS DATE)
                            + INTERVAL (CAST(CEIL({{ match_entry_hours_threshold }} / (hc.full_year_hours / DATEDIFF('day', MAKE_DATE(YEAR(CAST(hc.employee_hire_date AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST(hc.employee_hire_date AS DATE)) + 1, 1, 1))::DOUBLE)) AS INTEGER)) DAY
                            AS DATE
                        )
                    )
                    ELSE MAKE_DATE(hc.census_year, 12, 31)
                END
            WHEN hc.full_year_hours <= 0 THEN NULL::DATE
            {% if match_entry_hours_period == 'annual' %}
            WHEN (hc.full_year_hours + 1e-9) < {{ match_entry_hours_threshold }} THEN NULL::DATE
            {% endif %}
            ELSE CAST(
                CAST(hc.employee_hire_date AS DATE)
                + INTERVAL (CAST(CEIL({{ match_entry_hours_threshold }} / (hc.full_year_hours / DATEDIFF('day', MAKE_DATE(YEAR(CAST(hc.employee_hire_date AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST(hc.employee_hire_date AS DATE)) + 1, 1, 1))::DOUBLE)) AS INTEGER)) DAY
                AS DATE
            )
            {% else %}
            ELSE CAST(hc.employee_hire_date AS DATE)
            {% endif %}
        END AS match_hours_qual_date
        {% else %}
        NULL::DATE AS match_service_qual_date,
        NULL::DATE AS match_age_qual_date,
        NULL::DATE AS match_hours_qual_date
        {% endif %}
    FROM hours_calculation hc
),

entry_dates AS (
    SELECT
        eq.*,
        {% if core_has_entry_gate %}
        CASE
            WHEN eq.employee_hire_date IS NULL
              OR eq.core_hours_qual_date IS NULL
              OR eq.core_age_qual_date IS NULL THEN NULL::DATE
            ELSE {{ next_entry_date("GREATEST(eq.core_service_qual_date, eq.core_age_qual_date, eq.core_hours_qual_date)", "'" ~ core_entry_date_frequency ~ "'") }}
        END AS core_entry_date,
        {% if core_minimum_age_months is not none %}
        CASE
            WHEN eq.core_age_qual_date IS NULL THEN NULL::DATE
            ELSE {{ next_entry_date("eq.core_age_qual_date", "'" ~ core_entry_date_frequency ~ "'") }}
        END AS core_age_entry_date,
        {% else %}
        NULL::DATE AS core_age_entry_date,
        {% endif %}
        {% else %}
        NULL::DATE AS core_entry_date,
        NULL::DATE AS core_age_entry_date,
        {% endif %}
        {% if match_has_entry_gate %}
        CASE
            WHEN eq.employee_hire_date IS NULL
              OR eq.match_hours_qual_date IS NULL
              OR eq.match_age_qual_date IS NULL THEN NULL::DATE
            ELSE {{ next_entry_date("GREATEST(eq.match_service_qual_date, eq.match_age_qual_date, eq.match_hours_qual_date)", "'" ~ match_entry_date_frequency ~ "'") }}
        END AS match_entry_date,
        {% if match_minimum_age_months is not none %}
        CASE
            WHEN eq.match_age_qual_date IS NULL THEN NULL::DATE
            ELSE {{ next_entry_date("eq.match_age_qual_date", "'" ~ match_entry_date_frequency ~ "'") }}
        END AS match_age_entry_date
        {% else %}
        NULL::DATE AS match_age_entry_date
        {% endif %}
        {% else %}
        NULL::DATE AS match_entry_date,
        NULL::DATE AS match_age_entry_date
        {% endif %}
    FROM entry_qualification eq
),

entry_evaluated AS (
    SELECT
        ed.*,
        {% if core_has_entry_gate %}
        (
            ed.core_entry_date IS NOT NULL
            AND ed.core_entry_date <= '{{ simulation_year }}-12-31'::DATE
            AND (ed.termination_date IS NULL OR CAST(ed.termination_date AS DATE) >= ed.core_entry_date)
        ) AS core_meets_entry_gate,
        {% if core_prorate_comp_from_entry_date %}
        CASE
            WHEN ed.core_entry_date IS NOT NULL
             AND ed.core_entry_date > '{{ simulation_year }}-01-01'::DATE
             AND ed.core_entry_date <= '{{ simulation_year }}-12-31'::DATE
             AND ed.active_end_date >= GREATEST(ed.core_entry_date, ed.active_start_date)
            THEN GREATEST(0.0, LEAST(1.0,
                (DATEDIFF('day', GREATEST(ed.core_entry_date, ed.active_start_date), ed.active_end_date) + 1)::DOUBLE
                / NULLIF((DATEDIFF('day', ed.active_start_date, ed.active_end_date) + 1)::DOUBLE, 0.0)
            ))
            ELSE 1.0::DOUBLE
        END AS core_entry_proration_factor,
        {% else %}
        1.0::DOUBLE AS core_entry_proration_factor,
        {% endif %}
        {% else %}
        TRUE AS core_meets_entry_gate,
        1.0::DOUBLE AS core_entry_proration_factor,
        {% endif %}
        {% if match_has_entry_gate %}
        (
            ed.match_entry_date IS NOT NULL
            AND ed.match_entry_date <= '{{ simulation_year }}-12-31'::DATE
            AND (ed.termination_date IS NULL OR CAST(ed.termination_date AS DATE) >= ed.match_entry_date)
        ) AS match_meets_entry_gate,
        {% if match_prorate_comp_from_entry_date %}
        CASE
            WHEN ed.match_entry_date IS NOT NULL
             AND ed.match_entry_date > '{{ simulation_year }}-01-01'::DATE
             AND ed.match_entry_date <= '{{ simulation_year }}-12-31'::DATE
             AND ed.active_end_date >= GREATEST(ed.match_entry_date, ed.active_start_date)
            THEN GREATEST(0.0, LEAST(1.0,
                (DATEDIFF('day', GREATEST(ed.match_entry_date, ed.active_start_date), ed.active_end_date) + 1)::DOUBLE
                / NULLIF((DATEDIFF('day', ed.active_start_date, ed.active_end_date) + 1)::DOUBLE, 0.0)
            ))
            ELSE 1.0::DOUBLE
        END AS match_entry_proration_factor
        {% else %}
        1.0::DOUBLE AS match_entry_proration_factor
        {% endif %}
        {% else %}
        TRUE AS match_meets_entry_gate,
        1.0::DOUBLE AS match_entry_proration_factor
        {% endif %}
    FROM entry_dates ed
)

SELECT
    employee_id,
    simulation_year,
    employment_status_eoy AS employment_status,
    current_tenure,
    scheduled_hours_per_week,
    annual_hours_worked_int AS annual_hours_worked,

    -- Epic E058: Match eligibility with backward compatibility and sophisticated logic.
    -- Design/run-wide exclusion (#1430) and hire-date cutoff (#1425) apply on top of
    -- both modes so neither simple legacy mode nor exceptions can bypass them.
    CASE
        {% if match_run_disabled %}
        WHEN TRUE THEN FALSE
        {% elif match_excluded_designs %}
        WHEN plan_design_id IN ('{{ match_excluded_designs | join("', '") }}') THEN FALSE
        {% endif %}
        {% if match_hired_on_or_after is not none %}
        WHEN employee_hire_date IS NULL
          OR CAST(employee_hire_date AS DATE) < CAST('{{ match_hired_on_or_after }}' AS DATE)
        THEN FALSE
        {% endif %}
        {% if match_has_entry_gate %}
        WHEN NOT match_meets_entry_gate THEN FALSE
        {% endif %}
        -- Backward compatibility mode: use simple logic when apply_eligibility is false
        WHEN NOT {{ match_apply_eligibility }} THEN
            CASE
                WHEN employment_status_eoy = 'active' AND {{ meets_simple_hours }} THEN TRUE
                ELSE FALSE
            END
        -- Sophisticated match eligibility logic when apply_eligibility is true
        WHEN {{ meets_match_hours }}
         AND (
              -- Meets tenure normally
              current_tenure >= {{ match_minimum_tenure_years }}
              -- or allowed as a new hire this year
              OR ({{ 'true' if match_allow_new_hires else 'false' }} AND is_new_hire_this_year)
         )
         AND (
              -- Require active at EOY unless exceptions are allowed
              {% if match_require_active_eoy %}
                  employment_status_eoy = 'active'
                  OR ({{ 'true' if match_allow_terminated_new_hires else 'false' }} AND is_new_hire_this_year AND employment_status_eoy = 'terminated')
                  OR ({{ 'true' if match_allow_experienced_terminations else 'false' }} AND NOT is_new_hire_this_year AND employment_status_eoy = 'terminated')
              {% else %}
                  TRUE
              {% endif %}
         )
         -- If not allowed, exclude employees flagged as new-hire terminations even when termination is next year
         AND (
               {% if match_allow_terminated_new_hires %}
                   TRUE
               {% else %}
                   NOT (is_new_hire_this_year AND COALESCE(has_new_hire_termination, FALSE))
               {% endif %}
         )
         -- If not allowed, exclude employees with experienced termination in the current year
         AND (
                {% if match_allow_experienced_terminations %}
                    TRUE
                {% else %}
                    NOT (NOT is_new_hire_this_year AND COALESCE(has_experienced_termination, FALSE))
                {% endif %}
         )
        THEN TRUE
        ELSE FALSE
    END AS eligible_for_match,

    -- Epic E058: Match eligibility reason codes for auditability
    CASE
        {% if match_run_disabled %}
        WHEN TRUE THEN 'design_excluded'
        {% elif match_excluded_designs %}
        WHEN plan_design_id IN ('{{ match_excluded_designs | join("', '") }}') THEN 'design_excluded'
        {% endif %}
        {% if match_hired_on_or_after is not none %}
        WHEN employee_hire_date IS NULL THEN 'missing_hire_date'
        WHEN CAST(employee_hire_date AS DATE) < CAST('{{ match_hired_on_or_after }}' AS DATE) THEN 'hired_before_cutoff'
        {% endif %}
        {% if match_has_entry_gate %}
        WHEN employee_hire_date IS NULL THEN 'missing_hire_date'
        WHEN match_hours_qual_date IS NULL THEN 'entry_hours_unmet'
        {% if match_minimum_age_months is not none %}
        WHEN NOT match_meets_entry_gate AND (match_age_entry_date IS NULL OR match_age_entry_date > '{{ simulation_year }}-12-31'::DATE) THEN 'insufficient_age'
        {% endif %}
        WHEN NOT match_meets_entry_gate THEN 'before_entry_date'
        {% endif %}
        -- Backward compatibility mode
        WHEN NOT {{ match_apply_eligibility }} THEN
            CASE
                WHEN employment_status_eoy = 'active' AND annual_hours_worked >= 1000 THEN 'backward_compatibility_simple_rule'
                WHEN employment_status_eoy != 'active' THEN 'backward_compatibility_simple_rule'
                WHEN annual_hours_worked < 1000 THEN 'backward_compatibility_simple_rule'
                ELSE 'backward_compatibility_simple_rule'
            END
        -- Sophisticated eligibility mode reasons
        WHEN NOT {{ meets_match_hours }} THEN 'insufficient_hours'
        WHEN current_tenure < {{ match_minimum_tenure_years }}
             AND NOT ({{ 'true' if match_allow_new_hires else 'false' }} AND is_new_hire_this_year) THEN 'insufficient_tenure'
        {% if match_require_active_eoy %}
        WHEN employment_status_eoy != 'active'
             AND NOT ({{ 'true' if match_allow_terminated_new_hires else 'false' }} AND is_new_hire_this_year AND employment_status_eoy = 'terminated')
             AND NOT ({{ 'true' if match_allow_experienced_terminations else 'false' }} AND NOT is_new_hire_this_year AND employment_status_eoy = 'terminated') THEN 'inactive_eoy'
        {% endif %}
        {% if not match_allow_terminated_new_hires %}
        WHEN is_new_hire_this_year AND COALESCE(has_new_hire_termination, FALSE) THEN 'inactive_eoy'
        {% endif %}
        {% if not match_allow_experienced_terminations %}
        WHEN NOT is_new_hire_this_year AND COALESCE(has_experienced_termination, FALSE) THEN 'inactive_eoy'
        {% endif %}
        ELSE 'eligible'
    END AS match_eligibility_reason,

    -- Core eligibility: design/run-wide exclusion (#1430) and hire-date cutoff (#1424)
    -- apply on top of tenure, hours, and year-end rules so exceptions cannot bypass them.
    CASE
        {% if core_run_disabled %}
        WHEN TRUE THEN FALSE
        {% elif core_excluded_designs %}
        WHEN plan_design_id IN ('{{ core_excluded_designs | join("', '") }}') THEN FALSE
        {% endif %}
        {% if core_has_entry_gate %}
        WHEN NOT core_meets_entry_gate THEN FALSE
        {% endif %}
        WHEN {{ meets_core_hours }}
         {% if core_hired_on_or_after is not none %}
         AND employee_hire_date IS NOT NULL
         AND CAST(employee_hire_date AS DATE) >= CAST('{{ core_hired_on_or_after }}' AS DATE)
         {% endif %}
         AND (
              -- Meets tenure normally
              current_tenure >= {{ core_minimum_tenure_years }}
              -- or allowed as a new hire this year
              OR ({{ 'true' if core_allow_new_hires else 'false' }} AND is_new_hire_this_year)
         )
         AND (
              -- Require active at EOY unless exceptions are allowed
              {% if core_require_active_eoy %}
                  employment_status_eoy = 'active'
                  OR ({{ 'true' if core_allow_terminated_new_hires else 'false' }} AND is_new_hire_this_year AND employment_status_eoy = 'terminated')
                  OR ({{ 'true' if core_allow_experienced_terminations else 'false' }} AND NOT is_new_hire_this_year AND employment_status_eoy = 'terminated')
              {% else %}
                  TRUE
              {% endif %}
         )
         -- If not allowed, exclude employees flagged as new-hire terminations even when termination is next year
         AND (
               {% if core_allow_terminated_new_hires %}
                   TRUE
               {% else %}
                   NOT (is_new_hire_this_year AND COALESCE(has_new_hire_termination, FALSE))
               {% endif %}
         )
         -- If not allowed, exclude employees with experienced termination in the current year
         AND (
                {% if core_allow_experienced_terminations %}
                    TRUE
                {% else %}
                    NOT (NOT is_new_hire_this_year AND COALESCE(has_experienced_termination, FALSE))
                {% endif %}
         )
        THEN TRUE
        ELSE FALSE
    END AS eligible_for_core,

    -- Core eligibility reason codes for auditability (#1424, #1430)
    CASE
        {% if core_run_disabled %}
        WHEN TRUE THEN 'design_excluded'
        {% elif core_excluded_designs %}
        WHEN plan_design_id IN ('{{ core_excluded_designs | join("', '") }}') THEN 'design_excluded'
        {% endif %}
        {% if core_hired_on_or_after is not none %}
        WHEN employee_hire_date IS NULL THEN 'missing_hire_date'
        WHEN CAST(employee_hire_date AS DATE) < CAST('{{ core_hired_on_or_after }}' AS DATE) THEN 'hired_before_cutoff'
        {% endif %}
        {% if core_has_entry_gate %}
        WHEN employee_hire_date IS NULL THEN 'missing_hire_date'
        WHEN core_hours_qual_date IS NULL THEN 'entry_hours_unmet'
        {% if core_minimum_age_months is not none %}
        WHEN NOT core_meets_entry_gate AND (core_age_entry_date IS NULL OR core_age_entry_date > '{{ simulation_year }}-12-31'::DATE) THEN 'insufficient_age'
        {% endif %}
        WHEN NOT core_meets_entry_gate THEN 'before_entry_date'
        {% endif %}
        WHEN NOT {{ meets_core_hours }} THEN 'insufficient_hours'
        WHEN current_tenure < {{ core_minimum_tenure_years }}
             AND NOT ({{ 'true' if core_allow_new_hires else 'false' }} AND is_new_hire_this_year) THEN 'insufficient_tenure'
        {% if core_require_active_eoy %}
        WHEN employment_status_eoy != 'active'
             AND NOT ({{ 'true' if core_allow_terminated_new_hires else 'false' }} AND is_new_hire_this_year AND employment_status_eoy = 'terminated')
             AND NOT ({{ 'true' if core_allow_experienced_terminations else 'false' }} AND NOT is_new_hire_this_year AND employment_status_eoy = 'terminated') THEN 'inactive_eoy'
        {% endif %}
        {% if not core_allow_terminated_new_hires %}
        WHEN is_new_hire_this_year AND COALESCE(has_new_hire_termination, FALSE) THEN 'inactive_eoy'
        {% endif %}
        {% if not core_allow_experienced_terminations %}
        WHEN NOT is_new_hire_this_year AND COALESCE(has_experienced_termination, FALSE) THEN 'inactive_eoy'
        {% endif %}
        -- A NULL hire date (contracts off) makes the tests above NULL; keep the
        -- reason in step with eligible_for_core, defined earlier in this SELECT.
        WHEN NOT eligible_for_core AND employee_hire_date IS NULL THEN 'missing_hire_date'
        WHEN NOT eligible_for_core THEN 'inactive_eoy'
        ELSE 'eligible'
    END AS core_eligibility_reason,

    -- #1329: met the hours rule through the acquisition's join-year credit
    join_year_hours_credited,

    -- Combined eligibility flag for convenience (uses match criteria for backward compatibility)
    CASE
        WHEN employment_status_eoy = 'active' AND annual_hours_worked_int >= 1000 THEN TRUE
        ELSE FALSE
    END AS eligible_for_contributions,

    -- Metadata
    'prorated_hours_with_tenure' AS eligibility_method,

    -- Core eligibility metadata
    {{ core_minimum_tenure_years }} AS core_tenure_requirement,
    {{ core_minimum_hours }} AS core_hours_requirement,
    {{ core_require_active_eoy }} AS core_requires_active_eoy,
    {{ core_allow_new_hires }} AS core_allow_new_hires,
    {{ core_allow_terminated_new_hires }} AS core_allow_terminated_new_hires,
    {{ core_allow_experienced_terminations }} AS core_allow_experienced_terminations,
    {% if core_hired_on_or_after is not none %}
    CAST('{{ core_hired_on_or_after }}' AS DATE) AS core_hired_on_or_after,
    {% else %}
    CAST(NULL AS DATE) AS core_hired_on_or_after,
    {% endif %}

    -- Epic E058: Match eligibility metadata
    {{ match_apply_eligibility }} AS match_apply_eligibility,
    {{ match_minimum_tenure_years }} AS match_tenure_requirement,
    {{ match_minimum_hours }} AS match_hours_requirement,
    {{ match_require_active_eoy }} AS match_requires_active_eoy,
    {{ match_allow_new_hires }} AS match_allow_new_hires,
    {{ match_allow_terminated_new_hires }} AS match_allow_terminated_new_hires,
    {{ match_allow_experienced_terminations }} AS match_allow_experienced_terminations,
    {% if match_hired_on_or_after is not none %}
    CAST('{{ match_hired_on_or_after }}' AS DATE) AS match_hired_on_or_after,
    {% else %}
    CAST(NULL AS DATE) AS match_hired_on_or_after,
    {% endif %}

    -- Entry-date metadata and mid-year compensation proration factors
    core_entry_date,
    core_entry_proration_factor,
    match_entry_date,
    match_entry_proration_factor,

    CURRENT_TIMESTAMP AS created_at,
    '{{ var("scenario_id", "default") }}' AS scenario_id,
    plan_design_id

FROM entry_evaluated
ORDER BY employee_id
