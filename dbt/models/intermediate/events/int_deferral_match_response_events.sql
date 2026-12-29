{{ config(
  materialized='ephemeral',
  tags=['EVENT_GENERATION', 'E058_MATCH_RESPONSE']
) }}

{% set simulation_year = var('simulation_year') %}
{% set start_year = var('start_year', 2025) %}
{% set prev_year = (simulation_year | int) - 1 %}

{# E058: Match-responsive deferral adjustment configuration #}
{% set mr_enabled = var('deferral_match_response_enabled', false) %}
{% set upward_participation = require_number(var('deferral_match_response_upward_participation_rate', 0.40), 'deferral_match_response_upward_participation_rate') %}
{% set upward_maximize = require_number(var('deferral_match_response_upward_maximize_rate', 0.60), 'deferral_match_response_upward_maximize_rate') %}
{% set upward_partial_factor = require_number(var('deferral_match_response_upward_partial_factor', 0.50), 'deferral_match_response_upward_partial_factor') %}
{% set downward_enabled = var('deferral_match_response_downward_enabled', true) %}
{% set downward_participation = require_number(var('deferral_match_response_downward_participation_rate', 0.15), 'deferral_match_response_downward_participation_rate') %}
{% set downward_reduce_max = require_number(var('deferral_match_response_downward_reduce_to_max_rate', 0.70), 'deferral_match_response_downward_reduce_to_max_rate') %}
{% set downward_partial_factor = require_number(var('deferral_match_response_downward_partial_factor', 0.50), 'deferral_match_response_downward_partial_factor') %}

{# Match configuration #}
{% set employer_match_status = var('employer_match_status', 'deferral_based') %}
{# No match is paid for the run, so there is no match rate to respond to (#1430, #1432). #}
{% set match_run_disabled = employer_match_status == 'none' or not var('employer_match_enabled', true) %}
{# Pre-computed match-maximizing rate from Python export (avoids Jinja scoping issues).
   Feature 102: reads the always-on `employer_match_max_deferral_rate` ceiling directly
   (the former `deferral_match_response_match_max_rate` alias was a redundant copy of it). #}
{% set precomputed_match_max = require_number(var('employer_match_max_deferral_rate', none), 'employer_match_max_deferral_rate', allow_none=true) %}
{% set match_tiers = var('match_tiers', [
    {'employee_min': 0.00, 'employee_max': 0.03, 'match_rate': 1.00},
    {'employee_min': 0.03, 'employee_max': 0.05, 'match_rate': 0.50}
]) %}
{% set employer_match_graded_schedule = var('employer_match_graded_schedule', []) %}
{% set tenure_match_tiers = var('tenure_match_tiers', []) %}
{% set points_match_tiers = var('points_match_tiers', []) %}
{% set year_end_age = age_at_year_end('w.employee_birth_date', 'w.current_age', simulation_year) %}
{% set plan_design_parameters_config = var('plan_design_parameters', none) %}
{% set employer_match_config = var('employer_match', {}) or {} %}
{% set match_eligibility = employer_match_config.get('eligibility') or {} %}
{% set match_hired_on_or_after = require_optional_iso_date(
    match_eligibility.get('hired_on_or_after', none),
    'employer_match.eligibility.hired_on_or_after'
) %}
{% set match_excluded_designs = [] %}
{% if plan_design_parameters_config %}
  {% for design_id, parameters in plan_design_parameters_config | dictsort %}
    {% if parameters['match'].get('family', 'deferral_based') == 'none' %}
      {% do match_excluded_designs.append(design_id) %}
    {% endif %}
  {% endfor %}
{% endif %}

/*
  E058: Match-Responsive Deferral Adjustment Events

  Generates events when employees adjust deferrals in response to the
  match formula gap. Fires in the first simulation year only (D5 in plan.md).

  Selection uses deterministic HASH-based random (D4 in plan.md) with
  a unique salt '-match-response-' to ensure independent selection
  from enrollment optimization and escalation.
*/

{% if mr_enabled and (not match_run_disabled) and (simulation_year | int) == (start_year | int) %}

-- Calculate match-maximizing rate based on match mode
WITH
irs_limits AS (
  SELECT
    base_limit,
    catch_up_limit,
    catch_up_age_threshold,
    super_catch_up_limit,
    super_catch_up_age_min,
    super_catch_up_age_max
  FROM {{ ref('config_irs_limits') }}
  ORDER BY CASE WHEN limit_year = {{ simulation_year }} THEN 0 ELSE 1 END,
    ABS(limit_year - {{ simulation_year }})
  LIMIT 1
),
{% if plan_design_parameters_config %}
parameter_rows AS (
    {{ get_plan_design_parameters(plan_design_parameters_config) }}
),
plan_design_match_tiers AS (
    {{ get_plan_design_match_tiers(plan_design_parameters_config) }}
),
{% endif %}
match_maximizing_rate AS (
  {% if employer_match_status == 'deferral_based' %}
  -- Deferral-based: use pre-computed match max rate from Python config export
  -- (avoids Jinja2 scoping bug where set inside for loop doesn't update outer scope)
  {% if precomputed_match_max is not none %}
  SELECT {{ precomputed_match_max }}::DECIMAL(5,4) AS match_max_rate
  {% else %}
  -- Fallback: compute from match_tiers using Jinja namespace (scoping fix)
  SELECT
    {% set ns = namespace(max_employee_max=0.0) %}
    {% for tier in match_tiers %}
      {% if tier.employee_max is not none and tier.employee_max > ns.max_employee_max %}
        {% set ns.max_employee_max = tier.employee_max %}
      {% endif %}
    {% endfor %}
    {{ ns.max_employee_max }}::DECIMAL(5,4) AS match_max_rate
  {% endif %}
  {% elif employer_match_status == 'graded_by_service' %}
  -- Service-based: per-employee rate based on years of service
  -- Handled in eligible_employees CTE below (requires employee data)
  SELECT 0.06::DECIMAL(5,4) AS match_max_rate  -- placeholder, overridden per-employee
  {% elif employer_match_status == 'tenure_based' %}
  SELECT 0.06::DECIMAL(5,4) AS match_max_rate  -- placeholder, overridden per-employee
  {% elif employer_match_status == 'points_based' %}
  SELECT 0.06::DECIMAL(5,4) AS match_max_rate  -- placeholder, overridden per-employee
  {% else %}
  SELECT 0.06::DECIMAL(5,4) AS match_max_rate
  {% endif %}
),

-- Get initial enrollment rates for Year 1 (same pattern as escalation model)
initial_enrollment_rates AS (
    SELECT
        employee_id,
        employee_deferral_rate AS initial_deferral_rate,
        effective_date AS enrollment_date,
        ROW_NUMBER() OVER (
            PARTITION BY employee_id
            ORDER BY effective_date
        ) AS rn
    FROM {{ ref('int_enrollment_events') }}
    WHERE LOWER(event_type) = 'enrollment'
        AND scenario_id = '{{ var('scenario_id', 'default') }}'
        AND employee_id IS NOT NULL
        AND employee_deferral_rate IS NOT NULL
        AND simulation_year <= {{ simulation_year }}

    UNION ALL

    -- Include synthetic baseline enrollments for pre-enrolled census employees
    SELECT
        employee_id,
        employee_deferral_rate AS initial_deferral_rate,
        effective_date AS enrollment_date,
        ROW_NUMBER() OVER (
            PARTITION BY employee_id
            ORDER BY effective_date
        ) AS rn
    FROM {{ ref('int_synthetic_baseline_enrollment_events') }}
    WHERE employee_id IS NOT NULL
        AND employee_deferral_rate > 0
),

{% if (simulation_year | int) != (start_year | int) %}
-- Year 2+: Read current rates from previous year's state accumulator
-- Direct table reference to avoid circular dependency (R7 in research.md)
previous_year_rates AS (
    SELECT
        employee_id,
        current_deferral_rate,
        employee_enrollment_date
    FROM {{ target.schema }}.int_deferral_rate_state_accumulator
    WHERE simulation_year = {{ prev_year }}
      AND employee_id IS NOT NULL
),
{% endif %}

-- Eligible employees: active, enrolled, not new hires in current year
eligible_employees AS (
    SELECT
        w.employee_id,
        w.employee_ssn,
        w.employee_compensation,
        w.current_age,
        {{ irs_402g_limit_for_age(year_end_age, 'il') }} AS applicable_irs_limit,
        w.current_tenure,
        w.level_id,
        w.employment_status,
        w.is_enrolled_flag,
        assignment.plan_design_id,
        {% if (simulation_year | int) == (start_year | int) %}
        -- Year 1: Use enrollment events for current rate
        COALESCE(ier.initial_deferral_rate, 0.0)::DECIMAL(5,4) AS current_deferral_rate,
        {% else %}
        -- Year 2+: Use prior year accumulator
        COALESCE(pyr.current_deferral_rate, ier.initial_deferral_rate, 0.0)::DECIMAL(5,4) AS current_deferral_rate,
        {% endif %}

        -- Match-maximizing rate (per-employee for non-deferral-based modes)
        {% if plan_design_parameters_config %}
        COALESCE((
            SELECT MAX(tier.max_deferral_pct)
            FROM plan_design_match_tiers tier
            WHERE tier.plan_design_id = assignment.plan_design_id
              AND tier.formula_family = parameters.match_formula_family
              AND (
                tier.band_min_value IS NULL
                OR CASE
                  WHEN tier.formula_family = 'points_based'
                    THEN {{ year_end_age }} + FLOOR(w.current_tenure)
                  ELSE FLOOR(w.current_tenure)
                END >= tier.band_min_value
              )
              AND (
                tier.band_max_value IS NULL
                OR CASE
                  WHEN tier.formula_family = 'points_based'
                    THEN {{ year_end_age }} + FLOOR(w.current_tenure)
                  ELSE FLOOR(w.current_tenure)
                END < tier.band_max_value
              )
        ), 0)::DECIMAL(5,4) AS match_max_rate,
        {% elif employer_match_status == 'deferral_based' %}
        (SELECT match_max_rate FROM match_maximizing_rate)::DECIMAL(5,4) AS match_max_rate,
        {% elif employer_match_status == 'graded_by_service' %}
        ({{ get_tiered_match_max_deferral('FLOOR(w.current_tenure)', employer_match_graded_schedule, 0.06) }})::DECIMAL(5,4) AS match_max_rate,
        {% elif employer_match_status == 'tenure_based' %}
        ({{ get_tiered_match_max_deferral('FLOOR(w.current_tenure)', tenure_match_tiers, 0.06) }})::DECIMAL(5,4) AS match_max_rate,
        {% elif employer_match_status == 'points_based' %}
        {# Points = age on December 31 + FLOOR(tenure). Points tiers key on min_points, so use
           the points-aware macro (get_tiered_match_max_deferral expects min_years). #}
        ({{ get_points_based_max_deferral(year_end_age ~ ' + FLOOR(w.current_tenure)', points_match_tiers, 0.06) }})::DECIMAL(5,4) AS match_max_rate,
        {% elif employer_match_status == 'tenure_graded' %}
        ({{ tenure_graded_match_ceiling('FLOOR(w.current_tenure)', var('tenure_graded_bands', [])) }})::DECIMAL(5,4) AS match_max_rate,
        {% else %}
        0.06::DECIMAL(5,4) AS match_max_rate,
        {% endif %}

        -- Deterministic hash for upward selection
        (ABS(PLANALIGN_HASH(w.employee_id || '-match-response-' || CAST({{ simulation_year }} AS VARCHAR))) % 1000) / 1000.0 AS hash_value_up,
        -- Deterministic hash for downward selection (different salt)
        (ABS(PLANALIGN_HASH(w.employee_id || '-match-response-down-' || CAST({{ simulation_year }} AS VARCHAR))) % 1000) / 1000.0 AS hash_value_down

    FROM {{ ref('int_employee_compensation_by_year') }} w
    CROSS JOIN irs_limits il
    INNER JOIN {{ ref('int_plan_design_assignment_accumulator') }} assignment
        ON w.employee_id = assignment.employee_id
       AND w.simulation_year = assignment.simulation_year
       AND assignment.scenario_id = '{{ var('scenario_id', 'default') }}'
    {% if plan_design_parameters_config %}
    INNER JOIN parameter_rows parameters
        ON assignment.plan_design_id = parameters.plan_design_id
    {% endif %}
    LEFT JOIN initial_enrollment_rates ier
        ON w.employee_id = ier.employee_id AND ier.rn = 1
    {% if (simulation_year | int) != (start_year | int) %}
    LEFT JOIN previous_year_rates pyr
        ON w.employee_id = pyr.employee_id
    {% endif %}
    WHERE w.simulation_year = {{ simulation_year }}
        AND w.employment_status = 'active'
        AND w.employee_id IS NOT NULL
        -- Must be enrolled
        AND COALESCE(w.is_enrolled_flag, false) = true
        -- Exclude new hires in current simulation year (FR-012)
        AND NOT (w.employee_id LIKE 'NH_{{ simulation_year }}_%')
        {%- if match_hired_on_or_after is not none %}
        -- Exclude employees with no match under the hire-date cutoff (#1425)
        AND w.employee_hire_date IS NOT NULL
        AND CAST(w.employee_hire_date AS DATE) >= CAST('{{ match_hired_on_or_after }}' AS DATE)
        {%- endif %}
        {%- if match_excluded_designs %}
        -- Exclude employees whose assigned plan design has no employer match (#1430)
        AND parameters.match_formula_family != 'none'
        {%- endif %}
),

-- Upward response candidates: current rate below match-maximizing rate
upward_response_candidates AS (
    SELECT
        e.*,
        'upward' AS response_direction,
        CASE
            -- Maximizers: jump to match-maximizing rate
            WHEN e.hash_value_up < {{ upward_participation }} * {{ upward_maximize }}
            THEN e.match_max_rate
            -- Partial responders: close a fraction of the gap
            ELSE ROUND(
                (e.current_deferral_rate + {{ upward_partial_factor }} * (e.match_max_rate - e.current_deferral_rate))
                / 0.005
            ) * 0.005  -- Round to nearest 0.5% increment
        END AS raw_new_rate
    FROM eligible_employees e
    WHERE e.current_deferral_rate < e.match_max_rate
      AND e.hash_value_up < {{ upward_participation }}
),

-- Apply caps to upward rates
upward_events AS (
    SELECT
        employee_id,
        employee_ssn,
        'deferral_match_response'::VARCHAR AS event_type,
        {{ simulation_year }} AS simulation_year,
        DATE '{{ simulation_year }}-01-01' AS effective_date,
        -- Stop at the full-match target and retain the IRS rate-equivalent limit.
        LEAST(
            raw_new_rate,
            match_max_rate,
            CASE WHEN employee_compensation > 0
                 THEN FLOOR(applicable_irs_limit::DECIMAL / employee_compensation * 10000) / 10000
                 ELSE match_max_rate
            END
        )::DECIMAL(5,4) AS employee_deferral_rate,
        current_deferral_rate AS prev_employee_deferral_rate,
        response_direction,
        match_max_rate,
        employee_compensation AS compensation_amount,
        employee_compensation AS previous_compensation,
        current_age AS employee_age,
        current_tenure AS employee_tenure,
        level_id,
        hash_value_up AS event_probability
    FROM upward_response_candidates
),

{% if downward_enabled %}
-- Downward response candidates: current rate above match-maximizing rate
downward_response_candidates AS (
    SELECT
        e.*,
        'downward' AS response_direction,
        CASE
            -- Reducers: drop to match-maximizing rate
            WHEN e.hash_value_down < {{ downward_participation }} * {{ downward_reduce_max }}
            THEN e.match_max_rate
            -- Partial reducers: close a fraction of the gap downward
            ELSE ROUND(
                (e.current_deferral_rate - {{ downward_partial_factor }} * (e.current_deferral_rate - e.match_max_rate))
                / 0.005
            ) * 0.005  -- Round to nearest 0.5% increment
        END AS raw_new_rate
    FROM eligible_employees e
    WHERE e.current_deferral_rate > e.match_max_rate
      -- 0 means no match band covers the employee: nothing to respond to (#1432)
      AND e.match_max_rate > 0
      AND e.hash_value_down < {{ downward_participation }}
),

-- Apply floor to downward rates
downward_events AS (
    SELECT
        employee_id,
        employee_ssn,
        'deferral_match_response'::VARCHAR AS event_type,
        {{ simulation_year }} AS simulation_year,
        DATE '{{ simulation_year }}-01-01' AS effective_date,
        -- Floor at 0.0 (no negative deferral rates)
        GREATEST(raw_new_rate, 0.0)::DECIMAL(5,4) AS employee_deferral_rate,
        current_deferral_rate AS prev_employee_deferral_rate,
        response_direction,
        match_max_rate,
        employee_compensation AS compensation_amount,
        employee_compensation AS previous_compensation,
        current_age AS employee_age,
        current_tenure AS employee_tenure,
        level_id,
        hash_value_down AS event_probability
    FROM downward_response_candidates
),
{% endif %}

-- Combine upward and downward events
combined_events AS (
    SELECT * FROM upward_events
    -- Only include events where the rate actually changed
    WHERE employee_deferral_rate != prev_employee_deferral_rate

    {% if downward_enabled %}
    UNION ALL

    SELECT * FROM downward_events
    WHERE employee_deferral_rate != prev_employee_deferral_rate
    {% endif %}
)

-- Final output matching fct_yearly_events schema
SELECT
    employee_id,
    employee_ssn,
    event_type,
    simulation_year,
    effective_date,
    'Match response: ' || ROUND(prev_employee_deferral_rate * 100, 1) || '% → '
        || ROUND(employee_deferral_rate * 100, 1) || '% ('
        || response_direction || ', target ' || ROUND(match_max_rate * 100, 1) || '%)'
        AS event_details,
    compensation_amount,
    previous_compensation,
    employee_deferral_rate,
    prev_employee_deferral_rate,
    (employee_deferral_rate - prev_employee_deferral_rate)::DECIMAL(5,4) AS escalation_rate,
    employee_age,
    employee_tenure,
    level_id,
    -- Age and tenure bands using centralized macros
    {{ assign_age_band('employee_age') }} AS age_band,
    {{ assign_tenure_band('employee_tenure') }} AS tenure_band,
    event_probability,
    'match_response'::VARCHAR AS event_category
FROM combined_events

{% else %}
-- Feature disabled or not first year: return empty result set with correct schema
SELECT
    CAST(NULL AS VARCHAR)           AS employee_id,
    CAST(NULL AS VARCHAR)           AS employee_ssn,
    CAST('deferral_match_response' AS VARCHAR) AS event_type,
    CAST(NULL AS INTEGER)           AS simulation_year,
    CAST(NULL AS DATE)              AS effective_date,
    CAST(NULL AS VARCHAR)           AS event_details,
    CAST(NULL AS DECIMAL(15,2))     AS compensation_amount,
    CAST(NULL AS DECIMAL(15,2))     AS previous_compensation,
    CAST(NULL AS DECIMAL(5,4))      AS employee_deferral_rate,
    CAST(NULL AS DECIMAL(5,4))      AS prev_employee_deferral_rate,
    CAST(NULL AS DECIMAL(5,4))      AS escalation_rate,
    CAST(NULL AS SMALLINT)          AS employee_age,
    CAST(NULL AS DECIMAL(10,2))     AS employee_tenure,
    CAST(NULL AS SMALLINT)          AS level_id,
    CAST(NULL AS VARCHAR)           AS age_band,
    CAST(NULL AS VARCHAR)           AS tenure_band,
    CAST(NULL AS DECIMAL(5,4))      AS event_probability,
    'match_response'::VARCHAR       AS event_category
WHERE FALSE
{% endif %}
