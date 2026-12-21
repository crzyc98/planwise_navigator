{{ config(
    materialized='incremental',
    incremental_strategy='replace_simulation_year',
    on_schema_change='sync_all_columns',
    tags=['STATE_ACCUMULATION', 'DOMAIN_STATE']
) }}

{% set simulation_year = var('simulation_year', 2025) | int %}
{% set start_year = var('start_year', 2025) | int %}
{% set scenario_id = var('scenario_id', 'default') %}
{# A prior year written before #1226 has no acquisition_id; the column is added
   only after this query is built, so read NULL from it until then. #}
{% set prior_cols = (adapter.get_columns_in_relation(this) | map(attribute='name') | map('lower') | list) if is_incremental() else [] %}
{% set prior_has_acquisition_id = 'acquisition_id' in prior_cols %}
{% set prior_has_scheduled_annual_hours = 'scheduled_annual_hours' in prior_cols %}
{% set prior_has_census_hours_worked = 'census_hours_worked' in prior_cols %}
{% set prior_has_census_year = 'census_year' in prior_cols %}

-- Workforce-only state. Enrollment, deferral, eligibility, and benefit values
-- remain owned by their dedicated accumulators/calculations.
WITH prior_workforce AS (
  {% if is_incremental() and simulation_year > start_year %}
  SELECT
    employee_id,
    employee_ssn,
    employee_birth_date,
    employee_hire_date,
    full_year_equivalent_compensation AS employee_gross_compensation,
    current_age + 1 AS current_age,
    current_tenure + 1 AS current_tenure,
    level_id,
    CAST(NULL AS TIMESTAMP) AS termination_date,
    'active' AS employment_status,
    scheduled_hours_per_week,
    {{ 'scheduled_annual_hours' if prior_has_scheduled_annual_hours else 'CAST(scheduled_hours_per_week AS DOUBLE) * 52.0 AS scheduled_annual_hours' }},
    {{ 'census_hours_worked' if prior_has_census_hours_worked else 'CAST(NULL AS DOUBLE) AS census_hours_worked' }},
    {{ 'census_year' if prior_has_census_year else 'CAST(NULL AS INTEGER) AS census_year' }},
    {{ 'acquisition_id' if prior_has_acquisition_id else 'CAST(NULL AS VARCHAR) AS acquisition_id' }}
  FROM {{ this }}
  WHERE scenario_id = '{{ scenario_id }}'
    AND simulation_year = {{ simulation_year - 1 }}
    AND employment_status = 'active'
  {% else %}
  SELECT
    CAST(NULL AS VARCHAR) AS employee_id,
    CAST(NULL AS VARCHAR) AS employee_ssn,
    CAST(NULL AS TIMESTAMP) AS employee_birth_date,
    CAST(NULL AS TIMESTAMP) AS employee_hire_date,
    CAST(NULL AS DOUBLE) AS employee_gross_compensation,
    CAST(NULL AS BIGINT) AS current_age,
    CAST(NULL AS INTEGER) AS current_tenure,
    CAST(NULL AS INTEGER) AS level_id,
    CAST(NULL AS TIMESTAMP) AS termination_date,
    CAST(NULL AS VARCHAR) AS employment_status,
    CAST(NULL AS DECIMAL(5,2)) AS scheduled_hours_per_week,
    CAST(NULL AS DOUBLE) AS scheduled_annual_hours,
    CAST(NULL AS DOUBLE) AS census_hours_worked,
    CAST(NULL AS INTEGER) AS census_year,
    CAST(NULL AS VARCHAR) AS acquisition_id
  WHERE FALSE
  {% endif %}
),

base_workforce AS (
  {% if simulation_year == start_year %}
  SELECT
    baseline.employee_id,
    baseline.employee_ssn,
    baseline.employee_birth_date,
    baseline.employee_hire_date,
    baseline.current_compensation AS employee_gross_compensation,
    baseline.current_age,
    baseline.current_tenure,
    baseline.level_id,
    CAST(baseline.termination_date AS TIMESTAMP) AS termination_date,
    baseline.employment_status,
    census.scheduled_hours_per_week,
    census.scheduled_annual_hours,
    census.hours_worked AS census_hours_worked,
    census.census_year,
    CAST(NULL AS VARCHAR) AS acquisition_id
  FROM {{ ref('int_baseline_workforce') }} baseline
  LEFT JOIN {{ ref('stg_census_data') }} census
    ON baseline.employee_id = census.employee_id
  WHERE baseline.simulation_year = {{ simulation_year }}
  {% else %}
  SELECT * FROM prior_workforce
  {% endif %}
),

current_year_events AS (
  SELECT
    employee_id,
    employee_ssn,
    event_type,
    effective_date,
    event_details,
    compensation_amount,
    previous_compensation,
    employee_age,
    employee_tenure,
    level_id,
    event_category,
    acquisition_id
  FROM {{ ref('fct_yearly_events') }}
  WHERE scenario_id = '{{ scenario_id }}'
    AND simulation_year = {{ simulation_year }}
),

employee_events AS (
  SELECT
    employee_id,
    MAX(CASE WHEN UPPER(event_type) = 'TERMINATION' THEN effective_date END) AS termination_date,
    MAX(CASE WHEN UPPER(event_type) = 'TERMINATION' THEN event_details END) AS termination_reason,
    COUNT(CASE WHEN UPPER(event_type) = 'TERMINATION' THEN 1 END) > 0 AS has_termination,
    COUNT(CASE WHEN UPPER(event_type) = 'TERMINATION' AND event_category = 'new_hire_termination' THEN 1 END) > 0 AS is_new_hire_termination,
    MAX(CASE WHEN event_type = 'hire' THEN effective_date END) AS hire_date,
    MAX(CASE WHEN event_type = 'hire' THEN compensation_amount END) AS hire_salary,
    MAX(CASE WHEN event_type = 'hire' THEN employee_age END) AS hire_age,
    MAX(CASE WHEN event_type = 'hire' THEN employee_ssn END) AS hire_ssn,
    MAX(CASE WHEN event_type = 'hire' THEN level_id END) AS hire_level_id,
    -- #1226: acquired members carry prior service and their acquisition id
    MAX(CASE WHEN event_type = 'hire' THEN employee_tenure END) AS hire_tenure,
    MAX(CASE WHEN event_type = 'hire' THEN acquisition_id END) AS hire_acquisition_id,
    COUNT(CASE WHEN event_type = 'hire' THEN 1 END) > 0 AS is_new_hire,
    MAX(CASE WHEN event_type = 'promotion' THEN compensation_amount END) AS promotion_salary,
    MAX(CASE WHEN event_type = 'promotion' THEN level_id END) AS promotion_level_id,
    COUNT(CASE WHEN event_type = 'promotion' THEN 1 END) > 0 AS has_promotion,
    MAX(CASE WHEN event_type = 'raise' THEN compensation_amount END) AS merit_salary,
    MAX(CASE WHEN event_type = 'raise' AND previous_compensation > 0
      THEN (compensation_amount / previous_compensation) - 1.0 END) AS merit_raise_rate,
    COUNT(CASE WHEN event_type = 'raise' THEN 1 END) > 0 AS has_merit,
    -- #1229: a minimum wage floor sets pay on its date; a promotion or merit
    -- raise later in the year compounds on it.
    MAX(CASE WHEN event_type = {{ evt_minimum_wage() }} THEN compensation_amount END)
      AS minimum_wage_salary,
    MAX(CASE WHEN event_type = {{ evt_minimum_wage() }} THEN effective_date END)
      AS minimum_wage_date,
    MAX(CASE WHEN event_type = 'promotion' AND previous_compensation > 0
      THEN compensation_amount / previous_compensation END) AS promotion_ratio,
    MAX(CASE WHEN event_type = 'promotion' THEN effective_date END) AS promotion_date,
    MAX(CASE WHEN event_type = 'raise' THEN effective_date END) AS merit_date
  FROM current_year_events
  WHERE employee_id IS NOT NULL
  GROUP BY employee_id
),

existing_workforce AS (
  SELECT
    b.employee_id,
    b.employee_ssn,
    b.employee_birth_date,
    b.employee_hire_date,
    CASE
      WHEN e.minimum_wage_salary IS NOT NULL
        THEN {{ pay_after_minimum_wage('e', "MAKE_DATE(" ~ simulation_year ~ ", 12, 31)", 'TRUE') }}
      WHEN e.has_promotion AND e.has_merit AND e.merit_raise_rate IS NOT NULL
        THEN ROUND(e.promotion_salary * (1 + e.merit_raise_rate), 2)
      WHEN e.has_merit THEN e.merit_salary
      WHEN e.has_promotion THEN e.promotion_salary
      ELSE b.employee_gross_compensation
    END AS employee_gross_compensation,
    b.current_age,
    b.current_tenure,
    CASE WHEN e.has_promotion THEN CAST(e.promotion_level_id AS INTEGER)
      ELSE CAST(b.level_id AS INTEGER) END AS level_id,
    CASE WHEN e.has_termination THEN CAST(e.termination_date AS TIMESTAMP)
      ELSE b.termination_date END AS termination_date,
    CASE WHEN e.has_termination THEN {{ status_terminated() }}
      ELSE b.employment_status END AS employment_status,
    e.termination_reason,
    FALSE AS is_new_hire,
    b.scheduled_hours_per_week,
    b.scheduled_annual_hours,
    b.census_hours_worked,
    b.census_year,
    b.acquisition_id
  FROM base_workforce b
  LEFT JOIN employee_events e ON b.employee_id = e.employee_id
),

new_hires AS (
  SELECT
    CAST(e.employee_id AS VARCHAR) AS employee_id,
    e.hire_ssn AS employee_ssn,
    CAST('{{ simulation_year }}-01-01' AS DATE)
      - INTERVAL (e.hire_age * 365) DAY AS employee_birth_date,
    e.hire_date AS employee_hire_date,
    -- #1253: an acquired member can be raised to the minimum wage in the year they join
    COALESCE(e.minimum_wage_salary, e.hire_salary) AS employee_gross_compensation,
    e.hire_age AS current_age,
    CAST(COALESCE(e.hire_tenure, 0) AS INTEGER) AS current_tenure,
    CAST(e.hire_level_id AS INTEGER) AS level_id,
    CASE WHEN e.is_new_hire_termination OR e.has_termination
      THEN CAST(e.termination_date AS TIMESTAMP) END AS termination_date,
    CASE WHEN e.is_new_hire_termination OR e.has_termination
      THEN {{ status_terminated() }} ELSE {{ status_active() }} END AS employment_status,
    e.termination_reason,
    TRUE AS is_new_hire,
    hiring.scheduled_hours_per_week,
    hiring.scheduled_annual_hours,
    CAST(NULL AS DOUBLE) AS census_hours_worked,
    CAST(NULL AS INTEGER) AS census_year,
    e.hire_acquisition_id AS acquisition_id
  FROM employee_events e
  LEFT JOIN {{ ref('int_hiring_events') }} hiring
    ON e.employee_id = hiring.employee_id
   AND hiring.simulation_year = {{ simulation_year }}
  WHERE e.is_new_hire
),

deduplicated_workforce AS (
  SELECT * EXCLUDE (record_rank)
  FROM (
    SELECT
      workforce.*,
      ROW_NUMBER() OVER (
        PARTITION BY employee_id
        ORDER BY is_new_hire DESC, employee_gross_compensation DESC,
          termination_date ASC NULLS LAST
      ) AS record_rank
    FROM (
      SELECT * FROM existing_workforce
      UNION ALL
      SELECT * FROM new_hires
    ) workforce
  ) ranked
  WHERE record_rank = 1
),

compensation_events AS (
  SELECT
    employee_id,
    event_type,
    effective_date AS event_date,
    -- Promotion and merit are both priced from opening pay, so the later event
    -- must carry both. Otherwise earned pay drops after it, while ending salary
    -- compounds them in existing_workforce.
    CASE
      WHEN minimum_wage_date IS NOT NULL AND effective_date > minimum_wage_date
        AND event_type IN ({{ evt_promotion() }}, {{ evt_raise() }})
        THEN {{ pay_after_minimum_wage('events_with_pair', 'effective_date', "event_type = " ~ evt_raise()) }}
      WHEN merit_raise_rate IS NOT NULL AND promotion_salary IS NOT NULL AND (
        (event_type = {{ evt_raise() }} AND effective_date >= promotion_date)
        OR (event_type = {{ evt_promotion() }} AND effective_date > merit_date)
      ) THEN ROUND(promotion_salary * (1 + merit_raise_rate), 2)
      ELSE compensation_amount
    END AS new_compensation,
    previous_compensation,
    ROW_NUMBER() OVER (
      PARTITION BY employee_id
      ORDER BY effective_date,
        CASE event_type
          WHEN {{ evt_hire() }} THEN 1
          WHEN {{ evt_promotion() }} THEN 2
          WHEN {{ evt_raise() }} THEN 3
          WHEN {{ evt_minimum_wage() }} THEN 4
          WHEN {{ evt_termination() }} THEN 5
        END
    ) AS event_sequence
  FROM (
    SELECT
      *,
      MAX(CASE WHEN event_type = {{ evt_promotion() }} THEN compensation_amount END)
        OVER (PARTITION BY employee_id) AS promotion_salary,
      MAX(CASE WHEN event_type = {{ evt_promotion() }} THEN effective_date END)
        OVER (PARTITION BY employee_id) AS promotion_date,
      MAX(CASE WHEN event_type = {{ evt_raise() }} AND previous_compensation > 0
        THEN (compensation_amount / previous_compensation) - 1.0 END)
        OVER (PARTITION BY employee_id) AS merit_raise_rate,
      MAX(CASE WHEN event_type = {{ evt_raise() }} THEN effective_date END)
        OVER (PARTITION BY employee_id) AS merit_date,
      MAX(CASE WHEN event_type = {{ evt_promotion() }} AND previous_compensation > 0
        THEN compensation_amount / previous_compensation END)
        OVER (PARTITION BY employee_id) AS promotion_ratio,
      MAX(CASE WHEN event_type = {{ evt_minimum_wage() }} THEN compensation_amount END)
        OVER (PARTITION BY employee_id) AS minimum_wage_salary,
      MAX(CASE WHEN event_type = {{ evt_minimum_wage() }} THEN effective_date END)
        OVER (PARTITION BY employee_id) AS minimum_wage_date
    FROM current_year_events
  ) events_with_pair
  WHERE event_type IN (
    {{ evt_hire() }}, {{ evt_promotion() }}, {{ evt_raise() }},
    {{ evt_minimum_wage() }}, {{ evt_termination() }}
  )
),

event_boundaries AS (
  SELECT
    *,
    LEAD(event_date) OVER (
      PARTITION BY employee_id ORDER BY event_sequence
    ) AS next_event_date,
    LEAD(event_type) OVER (
      PARTITION BY employee_id ORDER BY event_sequence
    ) AS next_event_type
  FROM compensation_events
),

all_compensation_periods AS (
  SELECT
    e.employee_id,
    '{{ simulation_year }}-01-01'::DATE AS period_start,
    CASE
      WHEN e.event_type = 'termination' AND NOT EXISTS (
        SELECT 1 FROM compensation_events c
        WHERE c.employee_id = e.employee_id
          AND {{ is_compensation_event('c.event_type') }}
      ) THEN e.event_date
      ELSE e.event_date - INTERVAL 1 DAY
    END AS period_end,
    COALESCE(e.previous_compensation, w.employee_gross_compensation, 0) AS period_salary
  FROM event_boundaries e
  LEFT JOIN deduplicated_workforce w ON e.employee_id = w.employee_id
  WHERE e.event_sequence = 1
    AND e.event_date > '{{ simulation_year }}-01-01'::DATE
    AND e.event_type != 'hire'

  UNION ALL

  SELECT
    employee_id,
    event_date AS period_start,
    CASE WHEN next_event_type = 'termination' THEN next_event_date
      ELSE COALESCE(next_event_date - INTERVAL 1 DAY,
        '{{ simulation_year }}-12-31'::DATE) END AS period_end,
    new_compensation AS period_salary
  FROM event_boundaries
  WHERE {{ is_compensation_event('event_type') }}
    AND new_compensation IS NOT NULL
    AND new_compensation > 0
),

prorated_with_events AS (
  SELECT
    employee_id,
    SUM(period_salary * (DATE_DIFF('day', period_start, period_end) + 1)
      / DATE_DIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1)))
      AS prorated_annual_compensation,
    LIST({'s': CAST(period_start AS DATE), 'e': CAST(period_end AS DATE), 'sal': CAST(period_salary AS DOUBLE)})
      AS comp_periods
  FROM all_compensation_periods
  WHERE period_start IS NOT NULL
    AND period_end IS NOT NULL
    AND period_salary > 0
    AND period_start <= period_end
    AND period_start >= '{{ simulation_year }}-01-01'::DATE
    AND period_end <= '{{ simulation_year }}-12-31'::DATE
  GROUP BY employee_id
),

prorated_without_events AS (
  SELECT
    w.employee_id,
    CASE
      WHEN EXTRACT(YEAR FROM w.employee_hire_date) = {{ simulation_year }}
        THEN w.employee_gross_compensation
          * (DATE_DIFF('day', w.employee_hire_date,
            COALESCE(w.termination_date, '{{ simulation_year }}-12-31'::DATE)) + 1)
          / DATE_DIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1))
      WHEN w.employment_status = {{ status_terminated() }}
        AND EXTRACT(YEAR FROM w.termination_date) = {{ simulation_year }}
        THEN w.employee_gross_compensation
          * (DATE_DIFF('day', '{{ simulation_year }}-01-01'::DATE,
            w.termination_date) + 1)
          / DATE_DIFF('day', MAKE_DATE({{ simulation_year }}, 1, 1), MAKE_DATE({{ simulation_year }} + 1, 1, 1))
      ELSE w.employee_gross_compensation
    END AS prorated_annual_compensation,
    [{
      's': GREATEST(COALESCE(CAST(w.employee_hire_date AS DATE), '{{ simulation_year }}-01-01'::DATE), '{{ simulation_year }}-01-01'::DATE),
      'e': LEAST(COALESCE(CAST(w.termination_date AS DATE), '{{ simulation_year }}-12-31'::DATE), '{{ simulation_year }}-12-31'::DATE),
      'sal': CAST(w.employee_gross_compensation AS DOUBLE)
    }] AS comp_periods
  FROM deduplicated_workforce w
  WHERE NOT EXISTS (
    SELECT 1
    FROM compensation_events c
    WHERE c.employee_id = w.employee_id
  )
    AND w.employment_status = {{ status_active() }}
),

prorated_compensation AS (
  SELECT * FROM prorated_with_events
  UNION ALL
  SELECT * FROM prorated_without_events
)

SELECT
  '{{ scenario_id }}'::VARCHAR AS scenario_id,
  assignment.plan_design_id,
  w.employee_id,
  w.employee_ssn,
  CAST(w.employee_birth_date AS TIMESTAMP) AS employee_birth_date,
  CAST(w.employee_hire_date AS TIMESTAMP) AS employee_hire_date,
  CAST(w.termination_date AS TIMESTAMP) AS termination_date,
  w.termination_reason,
  w.employment_status,
  CASE
    WHEN w.is_new_hire AND w.employment_status = {{ status_active() }}
      AND EXTRACT(YEAR FROM w.employee_hire_date) = {{ simulation_year }}
      THEN 'new_hire_active'
    WHEN w.is_new_hire AND w.employment_status = {{ status_terminated() }}
      AND EXTRACT(YEAR FROM w.employee_hire_date) = {{ simulation_year }}
      THEN 'new_hire_termination'
    WHEN w.employment_status = {{ status_terminated() }}
      AND EXTRACT(YEAR FROM w.employee_hire_date) < {{ simulation_year }}
      THEN 'experienced_termination'
    ELSE 'continuous_active'
  END AS detailed_status_code,
  w.employee_gross_compensation AS current_compensation,
  COALESCE(p.prorated_annual_compensation, w.employee_gross_compensation)
    AS prorated_annual_compensation,
  p.comp_periods,
  w.employee_gross_compensation AS full_year_equivalent_compensation,
  w.current_age,
  CASE
    WHEN w.employment_status = {{ status_terminated() }}
      AND w.termination_date IS NOT NULL
      AND w.acquisition_id IS NOT NULL
      THEN {{ carried_tenure_at('w.employee_hire_date', 'w.current_tenure', simulation_year, 'w.termination_date') }}
    WHEN w.employment_status = {{ status_terminated() }}
      AND w.termination_date IS NOT NULL
      THEN {{ calculate_tenure('w.employee_hire_date', "MAKE_DATE(" ~ simulation_year ~ ", 12, 31)", 'w.termination_date') }}
    ELSE w.current_tenure
  END AS current_tenure,
  w.level_id,
  {{ assign_age_band('w.current_age') }} AS age_band,
  {{ assign_tenure_band('w.current_tenure') }} AS tenure_band,
  {{ simulation_year }}::INTEGER AS simulation_year,
  w.scheduled_hours_per_week,
  w.scheduled_annual_hours,
  w.census_hours_worked,
  w.census_year,
  CAST(w.acquisition_id AS VARCHAR) AS acquisition_id
FROM deduplicated_workforce w
LEFT JOIN prorated_compensation p ON w.employee_id = p.employee_id
INNER JOIN {{ ref('int_plan_design_assignment_accumulator') }} assignment
  ON w.employee_id = assignment.employee_id
 AND assignment.scenario_id = '{{ scenario_id }}'
 AND assignment.simulation_year = {{ simulation_year }}
ORDER BY 1, 2, 3, 19
