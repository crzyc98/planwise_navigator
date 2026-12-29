{{ config(
    materialized='table',
    tags=['eligibility', 'enrollment', 'EVENT_GENERATION', 'E023']
) }}

{% set simulation_year = var('simulation_year') | int %}
{% set scenario_id = var('scenario_id', 'default') %}
{% set minimum_age = var('plan_eligibility_minimum_age', var('minimum_age', 21)) | int %}
{% set plan_design_parameters_config = var('plan_design_parameters', none) %}
{% set plan_entry_date_frequency = var('plan_eligibility_entry_date_frequency', 'immediate') %}
{# #1227: members of these acquisitions enter on the acquisition date #}
{% set enter_on_acquisition_date = acquisitions_where('plan_entry', 'acquisition_date', 'acquisition_date') %}

WITH parameter_rows AS (
{% if plan_design_parameters_config %}
  {{ get_plan_design_parameters(plan_design_parameters_config) }}
{% else %}
  SELECT
    '{{ var('plan_design_id', 'default') }}'::VARCHAR AS plan_design_id,
    {{ require_number(var('plan_eligibility_waiting_period_days', 0), 'plan_eligibility_waiting_period_days') }}::INTEGER
      AS eligibility_waiting_period_days,
    '{{ (plan_entry_date_frequency | string) | replace("'", "''") }}'::VARCHAR
      AS eligibility_entry_date_frequency
{% endif %}
),

employee_candidates AS (
  SELECT
    employee_id,
    employee_ssn,
    CAST(employee_birth_date AS DATE) AS employee_birth_date,
    employee_hire_date::DATE AS employee_hire_date,
    current_age,
    current_tenure,
    level_id,
    employee_compensation AS current_compensation,
    age_band,
    tenure_band,
    simulation_year,
    1 AS source_priority
  FROM {{ ref('int_employee_compensation_by_year') }}
  WHERE simulation_year = {{ simulation_year }}
    AND employment_status = 'active'
    AND employee_id IS NOT NULL

  UNION ALL

  SELECT
    employee_id,
    employee_ssn,
    CAST('{{ simulation_year }}-01-01' AS DATE) - INTERVAL (COALESCE(employee_age, 21) * 365) DAY AS employee_birth_date,
    effective_date::DATE AS employee_hire_date,
    employee_age AS current_age,
    -- 0 for organic hires; acquired members carry their credited service
    CAST(employee_tenure AS DECIMAL(10,2)) AS current_tenure,
    level_id,
    compensation_amount AS current_compensation,
    age_band,
    tenure_band,
    simulation_year,
    2 AS source_priority
  FROM {{ ref('int_hiring_events') }}
  WHERE simulation_year = {{ simulation_year }}
    AND employee_id IS NOT NULL
),

employees AS (
  SELECT * EXCLUDE (source_priority, candidate_rank)
  FROM (
    SELECT
      candidate.*,
      ROW_NUMBER() OVER (
        PARTITION BY candidate.employee_id, candidate.simulation_year
        ORDER BY candidate.source_priority
      ) AS candidate_rank
    FROM employee_candidates candidate
  ) ranked
  WHERE candidate_rank = 1
),

-- Census employees are taken as given: the plan's minimum age applies only to
-- employees the simulation adds (#1474). The baseline keeps its start-year rows,
-- so they stay exempt in later years.
census_employees AS (
  SELECT DISTINCT employee_id
  FROM {{ ref('int_baseline_workforce') }}
  WHERE employee_id IS NOT NULL
),

employee_waiting_periods AS (
  SELECT
    assignment.plan_design_id,
    employee.*,
    CASE
      WHEN census.employee_id IS NOT NULL THEN 0
      ELSE {{ minimum_age }}
    END::INTEGER AS applied_minimum_age,
    {% if enter_on_acquisition_date %}
    CASE
      WHEN {{ acquisition_id_of('employee.employee_id', enter_on_acquisition_date) }} IS NOT NULL
        THEN 0
      ELSE parameters.eligibility_waiting_period_days
    END AS waiting_period_days,
    CASE
      WHEN {{ acquisition_id_of('employee.employee_id', enter_on_acquisition_date) }} IS NOT NULL
        THEN 'immediate'
      ELSE parameters.eligibility_entry_date_frequency
    END AS entry_date_frequency
    {% else %}
    parameters.eligibility_waiting_period_days AS waiting_period_days,
    parameters.eligibility_entry_date_frequency AS entry_date_frequency
    {% endif %}
  FROM employees employee
  INNER JOIN {{ ref('int_plan_design_assignment_accumulator') }} assignment
    ON employee.employee_id = assignment.employee_id
   AND employee.simulation_year = assignment.simulation_year
   AND assignment.scenario_id = '{{ scenario_id }}'
  INNER JOIN parameter_rows parameters
    ON assignment.plan_design_id = parameters.plan_design_id
  LEFT JOIN census_employees census
    ON employee.employee_id = census.employee_id
),

eligibility_dates AS (
  SELECT
    '{{ scenario_id }}'::VARCHAR AS scenario_id,
    employee.*,
    {{ minimum_age }}::INTEGER AS minimum_age,
    CAST(
      employee.employee_hire_date + INTERVAL (employee.waiting_period_days) DAY
      AS DATE
    ) AS raw_service_date,
    CASE
      WHEN employee.entry_date_frequency != 'immediate'
       AND employee.applied_minimum_age > 0
       AND employee.employee_birth_date IS NOT NULL
      THEN CAST(employee.employee_birth_date + INTERVAL (employee.applied_minimum_age * 12) MONTH AS DATE)
      ELSE CAST(employee.employee_hire_date + INTERVAL (employee.waiting_period_days) DAY AS DATE)
    END AS raw_age_date
  FROM employee_waiting_periods employee
),

eligibility_snapped AS (
  SELECT
    ed.*,
    {{ next_entry_date(
      'GREATEST(ed.raw_service_date, ed.raw_age_date)',
      'ed.entry_date_frequency'
    ) }} AS plan_eligibility_date
  FROM eligibility_dates ed
),

eligibility_calculation AS (
  SELECT
    es.*,
    es.current_age >= es.applied_minimum_age AS meets_age_requirement,
    CASE
      WHEN es.waiting_period_days = 0 AND es.entry_date_frequency = 'immediate' THEN TRUE
      ELSE es.plan_eligibility_date <= MAKE_DATE(es.simulation_year::INTEGER, 12, 31)
    END AS meets_tenure_requirement
  FROM eligibility_snapped es
)

SELECT
  scenario_id,
  plan_design_id,
  employee_id,
  employee_ssn,
  simulation_year,
  employee_hire_date,
  current_age,
  current_tenure,
  level_id,
  current_compensation,
  age_band,
  tenure_band,
  waiting_period_days,
  entry_date_frequency,
  minimum_age,
  applied_minimum_age,
  plan_eligibility_date,
  meets_age_requirement,
  meets_tenure_requirement,
  meets_age_requirement AND meets_tenure_requirement AS is_plan_eligible,
  CASE
    WHEN meets_age_requirement AND meets_tenure_requirement THEN 'eligible'
    WHEN NOT meets_age_requirement THEN 'not_eligible_age'
    WHEN NOT meets_tenure_requirement THEN 'not_eligible_tenure'
    ELSE 'not_eligible_other'
  END AS eligibility_status,
  CASE
    WHEN current_age < applied_minimum_age THEN (applied_minimum_age - current_age) * 365
    WHEN plan_eligibility_date > MAKE_DATE(simulation_year::INTEGER, 12, 31)
    THEN DATE_DIFF('day', MAKE_DATE(simulation_year::INTEGER, 12, 31), plan_eligibility_date)
    ELSE 0
  END AS days_until_eligible,
  CASE
    WHEN meets_age_requirement AND meets_tenure_requirement
    THEN GREATEST(
      plan_eligibility_date,
      MAKE_DATE(FLOOR(simulation_year - current_age + applied_minimum_age)::INTEGER, 1, 1)
    )
    ELSE NULL
  END AS eligibility_effective_date,
  CURRENT_TIMESTAMP AS determination_timestamp,
  'plan_eligibility' AS eligibility_type,
  'assignment_aware_rule_based' AS determination_method
FROM eligibility_calculation
ORDER BY employee_id
