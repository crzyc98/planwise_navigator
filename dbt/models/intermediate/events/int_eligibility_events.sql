{{ config(
  materialized='incremental',
  incremental_strategy='replace_simulation_year',
  year_partition_scope='year',
  on_schema_change='sync_all_columns',
  tags=['EVENT_GENERATION']
) }}

/*
  DC Plan Eligibility Events (Feature 086)

  Generates one DC_PLAN_ELIGIBILITY event per employee per simulation when they
  first satisfy all plan participation requirements:
    - meets_age_requirement  (current_age >= plan_eligibility_minimum_age;
      always met by census employees, who are taken as given, #1474)
    - meets_tenure_requirement (days_since_hire >= plan_eligibility_waiting_period_days)

  Both gates must be jointly satisfied (is_plan_eligible = true).

  Covers both populations:
    1. Census employees (EMP_*): sourced from int_plan_eligibility_determination,
       which reads current-year compensation and hiring candidates.
       Someone below the plan's minimum age gets minimum_age 0 in event_details
    2. Employees the simulation adds (new hires and acquired members): sourced
       from the same model, which applies the waiting period and the minimum age

  Waiting Period Observability (T011 verification — 2026-05-20):
    Two runs of simulation_year=2025 with plan_eligibility_waiting_period_days=0 vs 90:
      Employee NH_2025_000010 (hired 2025-01-11, age 25):
        waiting_period=0  → effective_date = 2025-01-01 (immediately eligible)
        waiting_period=90 → effective_date = 2025-04-11 (hire_date + 90 days)
    Date difference = exactly 90 days. Configuration change is fully observable.

  Deduplication:
    Year 1 (start_year): All newly-eligible employees receive an event.
    Year 2+: Anti-join against {{ this }} excludes employees who already
             received an eligibility event in any prior simulation year.

  effective_date for census employees = eligibility_effective_date from
    int_plan_eligibility_determination (exact computed date).
  effective_date for new hires = GREATEST(hire_date + waiting_period_days,
    age_threshold_jan1) when both gates are met.
*/

{% set simulation_year = var('simulation_year') | int %}
{% set start_year = var('start_year', 2025) | int %}
-- One authoritative assignment-aware relation covers continuing employees and
-- current-year hires with their design-specific waiting period.
WITH eligible_this_year AS (
  SELECT
    employee_id,
    employee_ssn,
    simulation_year,
    current_age,
    current_tenure,
    level_id,
    age_band,
    tenure_band,
    waiting_period_days,
    -- Only exempt census employees are eligible below the plan's minimum age.
    -- Those at or above it are exempt too, but keep the plan's value on purpose,
    -- so their events don't change (#1474).
    CASE WHEN current_age < minimum_age THEN applied_minimum_age ELSE minimum_age END
      AS minimum_age,
    eligibility_effective_date
  FROM {{ ref('int_plan_eligibility_determination') }}
  WHERE simulation_year = {{ simulation_year }}
    AND is_plan_eligible = true
    AND eligibility_effective_date IS NOT NULL
),

{% if simulation_year != start_year %}
already_eligible AS (
  SELECT DISTINCT employee_id
  FROM {{ this }}
  WHERE simulation_year < {{ simulation_year }}
),
{% endif %}

-- Feature 103: employees whose plan eligibility is overridden ineligible — suppress
-- their DC_PLAN_ELIGIBILITY event entirely (no event is emitted for the period).
plan_ineligible_override AS (
  SELECT employee_id
  FROM {{ ref('int_plan_eligibility_override') }}
  WHERE simulation_year = {{ simulation_year }}
    AND is_plan_ineligible_override
),

newly_eligible AS (
  SELECT e.*
  FROM eligible_this_year e
  LEFT JOIN plan_ineligible_override pio ON e.employee_id = pio.employee_id
  LEFT JOIN {{ ref('int_employee_termination_dates') }} t
    ON e.employee_id = t.employee_id
    AND e.simulation_year = t.simulation_year
  {% if simulation_year != start_year %}
  LEFT JOIN already_eligible ae ON e.employee_id = ae.employee_id
  {% endif %}
  WHERE pio.employee_id IS NULL  -- Feature 103: drop overridden-ineligible employees
    AND (
      t.termination_date IS NULL
      OR CAST(e.eligibility_effective_date AS DATE) <= t.termination_date
    )
  {% if simulation_year != start_year %}
    AND ae.employee_id IS NULL
  {% endif %}
)

SELECT
  employee_id,
  employee_ssn,
  {{ evt_eligibility() }}                                    AS event_type,
  {{ simulation_year }}                                      AS simulation_year,
  eligibility_effective_date                                 AS effective_date,
  -- Feature 103: annotate reason/source for parity with the Python event layer
  -- (EligibilityPayload). Suppressed (overridden-ineligible) employees never reach
  -- this SELECT, so emitted events always reflect normal age/service eligibility.
  '{"eligibility_date":"'
    || CAST(CAST(eligibility_effective_date AS DATE) AS VARCHAR)
    || '","waiting_period_days":'
    || CAST(waiting_period_days AS VARCHAR)
    || ',"minimum_age":'
    || CAST(minimum_age AS VARCHAR)
    || ',"reason":"age_and_service","source":"plan_rules"}'  AS event_details,
  NULL::DECIMAL(10, 2)                                       AS compensation_amount,
  NULL::DECIMAL(10, 2)                                       AS previous_compensation,
  NULL::DECIMAL(5, 4)                                        AS employee_deferral_rate,
  NULL::DECIMAL(5, 4)                                        AS prev_employee_deferral_rate,
  current_age                                                AS employee_age,
  current_tenure                                             AS employee_tenure,
  level_id,
  age_band,
  tenure_band,
  1.0                                                        AS event_probability,
  {{ cat_eligibility() }}                                    AS event_category
FROM newly_eligible
