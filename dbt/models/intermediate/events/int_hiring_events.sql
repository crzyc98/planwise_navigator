{{ config(
  materialized='table',
  tags=['EVENT_GENERATION', 'E068A_EPHEMERAL']
) }}

-- depends_on: {{ ref('int_acquisition_hire_events') }}

{% set simulation_year = var('simulation_year') %}
{% set start_year = var('start_year', 2025) | int %}
{% set acquisitions_join_this_year = acquisitions_joining(simulation_year) | length > 0 %}

-- Generate hiring events based on centralized workforce needs calculations
-- Refactored to use int_workforce_needs as single source of truth

WITH workforce_needs AS (
  -- Get hiring requirements from centralized workforce planning
  SELECT
    workforce_needs_id,
    scenario_id,
    simulation_year,
    total_hires_needed,
    starting_workforce_count,
    target_growth_rate,
    expected_experienced_terminations,
    expected_new_hire_terminations,
    calculated_net_change,
    target_ending_workforce
  FROM {{ ref('int_workforce_needs') }}
  WHERE simulation_year = {{ simulation_year }}
    AND scenario_id = '{{ var('scenario_id', 'default') }}'
),

-- Get detailed hiring needs by level
workforce_needs_by_level AS (
  SELECT
    level_id,
    hires_needed,
    new_hire_avg_compensation
  FROM {{ ref('int_workforce_needs_by_level') }}
  WHERE simulation_year = {{ simulation_year }}
    AND scenario_id = '{{ var('scenario_id', 'default') }}'
),

-- Generate hire sequence using workforce needs by level
hire_sequence AS (
  SELECT
    ROW_NUMBER() OVER (ORDER BY wnbl.level_id, seq.i) AS hire_sequence_num,
    wnbl.level_id,
    seq.i AS level_slot,
    wnbl.hires_needed,
    wnbl.new_hire_avg_compensation
  FROM workforce_needs_by_level wnbl
  CROSS JOIN UNNEST(range(1::BIGINT, CAST(wnbl.hires_needed AS BIGINT) + 1)) AS seq(i)
  WHERE wnbl.hires_needed > 0
),

-- E082: Load age distribution from configurable seed file
-- Falls back to 'default' scenario if no scenario-specific config exists.
-- The `new_hire_age_distribution` var (list of {"age": int, "weight": float})
-- overrides the seed entirely when provided -- the same var the calibration
-- panel and the full simulation config both flow through, so a distribution
-- tuned in calibration transfers verbatim to a production run.
{% set age_dist_var = var('new_hire_age_distribution', none) %}
age_distribution AS (
  {% if age_dist_var is not none and age_dist_var | length > 0 %}
  SELECT
    hire_age,
    age_weight,
    SUM(age_weight) OVER (ORDER BY hire_age ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cumulative_weight
  FROM (
    VALUES
    {% for item in age_dist_var %}
      ({{ item.age | int }}, CAST({{ item.weight | float }} AS DOUBLE)){% if not loop.last %},{% endif %}
    {% endfor %}
  ) AS ad(hire_age, age_weight)
  {% else %}
  SELECT
    hire_age,
    age_weight,
    SUM(age_weight) OVER (ORDER BY hire_age ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cumulative_weight
  FROM {{ ref('config_new_hire_age_distribution') }}
  WHERE scenario_id = COALESCE(
    NULLIF('{{ var('scenario_id', 'default') }}', 'default'),
    'default'
  )
  -- If scenario-specific config doesn't exist, fall back to default
  OR (scenario_id = 'default' AND NOT EXISTS (
    SELECT 1 FROM {{ ref('config_new_hire_age_distribution') }}
    WHERE scenario_id = '{{ var('scenario_id', 'default') }}'
      AND scenario_id != 'default'
  ))
  {% endif %}
),

-- Get total weight for normalization (should be 1.0 but normalize just in case)
age_distribution_normalized AS (
  SELECT
    hire_age,
    age_weight,
    cumulative_weight / MAX(cumulative_weight) OVER () AS normalized_cumulative_weight
  FROM age_distribution
),

{% set hours_dist_var = var('new_hire_hours_distribution', none) %}
{% set scale_new_hire_pay_by_hours = var('scale_new_hire_pay_by_hours', false) %}
{% if hours_dist_var is not none and hours_dist_var | length > 0 %}
hours_distribution AS (
  SELECT
    band_idx,
    annual_hours,
    hours_weight,
    pay_factor,
    SUM(hours_weight) OVER (ORDER BY band_idx ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cumulative_weight
  FROM (
    VALUES
    {% for item in hours_dist_var %}
      (
        {{ loop.index }},
        CAST({{ item.annual_hours | float }} AS DOUBLE),
        CAST({{ item.weight | float }} AS DOUBLE),
        {% if item.pay_factor is defined and item.pay_factor is not none -%}
        CAST({{ item.pay_factor | float }} AS DOUBLE)
        {%- else -%}
        LEAST(1.0, CAST({{ item.annual_hours | float }} AS DOUBLE) / 2080.0)
        {%- endif %}
      ){% if not loop.last %},{% endif %}
    {% endfor %}
  ) AS hd(band_idx, annual_hours, hours_weight, pay_factor)
  WHERE hours_weight > 0
),
hours_distribution_normalized AS (
  SELECT
    band_idx,
    annual_hours,
    ROUND(annual_hours / 52.0, 2)::DECIMAL(5,2) AS weekly_hours,
    pay_factor,
    cumulative_weight / MAX(cumulative_weight) OVER () AS normalized_cumulative_weight
  FROM hours_distribution
),
{% endif %}

{% set match_hours = var('match_replacement_hours', false) and not hours_dist_var and not var('part_time_new_hire_pct', 0) %}
{% if match_hours %}
-- Preserve the actual modeled schedule for a replacement, including imputed hours.
-- Exclude imputed medians from growth sampling so they do not skew the census mix.
departures AS (
  SELECT
    t.level_id,
    ROW_NUMBER() OVER (PARTITION BY t.level_id ORDER BY t.employee_id) AS slot,
    CASE WHEN w.scheduled_hours_per_week > 0 THEN w.scheduled_hours_per_week ELSE 40.0 END AS weekly_hours
  FROM {{ ref('int_termination_events') }} t
  {% if simulation_year | int == start_year %}
  LEFT JOIN {{ ref('stg_census_data') }} w USING (employee_id)
  {% else %}
  LEFT JOIN {{ ref('int_active_employees_prev_year_snapshot') }} w USING (employee_id)
  {% endif %}
  WHERE t.simulation_year = {{ simulation_year }}
),
census_pool AS (
  SELECT
    b.level_id,
    LIST(COALESCE(s.scheduled_hours_per_week, 40.0) ORDER BY b.employee_id) AS schedules
  FROM {{ ref('int_baseline_workforce') }} b
  JOIN {{ ref('stg_census_data') }} s USING (employee_id)
  WHERE b.simulation_year = {{ start_year }}
    AND b.employment_status = 'active'
    AND COALESCE(s.scheduled_hours_per_week, 40.0) > 0
    AND s.scheduled_hours_source IS DISTINCT FROM 'hours_worked_hire_median'
  GROUP BY GROUPING SETS ((b.level_id), ())
),
{% endif %}

-- E082: Assign ages using weighted selection from configurable seed
-- Uses deterministic pseudo-random value based on sequence number for reproducibility
hire_sequence_with_random AS (
  SELECT
    hs.*,
    -- Generate deterministic pseudo-random value between 0 and 1
    -- Uses modulo of hash to create reproducible distribution
    -- Cast to DOUBLE first to avoid integer overflow issues
    ABS(MOD(PLANALIGN_HASH(CONCAT(CAST(hs.hire_sequence_num AS VARCHAR), '_age_', CAST({{ simulation_year }} AS VARCHAR), '_seed_', '{{ subsystem_seed('hiring') }}'))::DOUBLE, 1000000.0)) / 1000000.0 AS age_random_value,
    ABS(MOD(PLANALIGN_HASH(CONCAT(CAST(hs.hire_sequence_num AS VARCHAR), '_hours_', CAST({{ simulation_year }} AS VARCHAR), '_seed_', '{{ subsystem_seed('hiring') }}'))::DOUBLE, 1000000.0)) / 1000000.0 AS hours_random_value
  FROM hire_sequence hs
),

-- Match each hire to an age bucket based on cumulative weight
hire_with_age AS (
  SELECT
    hsr.*,
    (SELECT ad.hire_age
     FROM age_distribution_normalized ad
     WHERE ad.normalized_cumulative_weight >= hsr.age_random_value
     ORDER BY ad.normalized_cumulative_weight
     LIMIT 1
    ) AS assigned_age,
    {% if hours_dist_var is not none and hours_dist_var | length > 0 %}
    (SELECT hd.annual_hours
     FROM hours_distribution_normalized hd
     WHERE hd.normalized_cumulative_weight >= hsr.hours_random_value
     ORDER BY hd.normalized_cumulative_weight, hd.band_idx
     LIMIT 1
    ) AS assigned_annual_hours,
    (SELECT hd.weekly_hours
     FROM hours_distribution_normalized hd
     WHERE hd.normalized_cumulative_weight >= hsr.hours_random_value
     ORDER BY hd.normalized_cumulative_weight, hd.band_idx
     LIMIT 1
    ) AS assigned_weekly_hours,
    (SELECT hd.pay_factor
     FROM hours_distribution_normalized hd
     WHERE hd.normalized_cumulative_weight >= hsr.hours_random_value
     ORDER BY hd.normalized_cumulative_weight, hd.band_idx
     LIMIT 1
    ) AS assigned_pay_factor
    {% elif match_hours %}
    COALESCE(
      d.weekly_hours,
      c.schedules[1 + CAST(FLOOR(hsr.hours_random_value * LEN(c.schedules)) AS BIGINT)],
      g.schedules[1 + CAST(FLOOR(hsr.hours_random_value * LEN(g.schedules)) AS BIGINT)],
      40.0
    )
      AS assigned_weekly_hours,
    ROUND(assigned_weekly_hours * 52.0) AS assigned_annual_hours,
    GREATEST(0.1, LEAST(1.0, assigned_weekly_hours / 40.0)) AS assigned_pay_factor
    {% else %}
    CASE
      WHEN ABS(MOD(PLANALIGN_HASH(CONCAT(CAST(hsr.hire_sequence_num AS VARCHAR), '_pt_', CAST({{ simulation_year }} AS VARCHAR), '_seed_', '{{ subsystem_seed('hiring') }}'))::DOUBLE, 1000000.0)) / 1000000.0
           < {{ require_number(var('part_time_new_hire_pct', 0.0), 'part_time_new_hire_pct') }}
      THEN 1040.0::DOUBLE
      ELSE NULL::DOUBLE
    END AS assigned_annual_hours,
    CASE
      WHEN ABS(MOD(PLANALIGN_HASH(CONCAT(CAST(hsr.hire_sequence_num AS VARCHAR), '_pt_', CAST({{ simulation_year }} AS VARCHAR), '_seed_', '{{ subsystem_seed('hiring') }}'))::DOUBLE, 1000000.0)) / 1000000.0
           < {{ require_number(var('part_time_new_hire_pct', 0.0), 'part_time_new_hire_pct') }}
      THEN 20.0::DECIMAL(5,2)
      ELSE NULL::DECIMAL(5,2)
    END AS assigned_weekly_hours,
    CASE
      WHEN ABS(MOD(PLANALIGN_HASH(CONCAT(CAST(hsr.hire_sequence_num AS VARCHAR), '_pt_', CAST({{ simulation_year }} AS VARCHAR), '_seed_', '{{ subsystem_seed('hiring') }}'))::DOUBLE, 1000000.0)) / 1000000.0
           < {{ require_number(var('part_time_new_hire_pct', 0.0), 'part_time_new_hire_pct') }}
      THEN 0.5::DOUBLE
      ELSE 1.0::DOUBLE
    END AS assigned_pay_factor
    {% endif %}
  FROM hire_sequence_with_random hsr
  {% if match_hours %}
  LEFT JOIN departures d ON d.level_id = hsr.level_id AND d.slot = hsr.level_slot
  LEFT JOIN census_pool c ON c.level_id = hsr.level_id
  LEFT JOIN census_pool g ON g.level_id IS NULL
  {% endif %}
),

-- Assign attributes to each new hire
new_hire_assignments AS (
  SELECT
    hwa.hire_sequence_num,
    hwa.level_id,

    -- Generate deterministic employee ID (no random UUID to ensure consistency)
    'NH_' || CAST({{ simulation_year }} AS VARCHAR) || '_' ||
    LPAD(CAST(hwa.hire_sequence_num AS VARCHAR), 6, '0') AS employee_id,

    -- Generate SSN using 900M range with year offsets to prevent census collisions
    -- Census uses 100M range (SSN-100000001+), new hires use 900M+ range
    -- Format: 900 + (year_offset * 100000) + sequence_num
    'SSN-' || LPAD(CAST(900000000 + ({{ simulation_year }} - {{ start_year }}) * 100000 + hwa.hire_sequence_num AS VARCHAR), 9, '0') AS employee_ssn,

    -- E082: Age from weighted distribution
    COALESCE(hwa.assigned_age, 32) AS employee_age,

    -- Birth date calculation based on assigned age
    CAST('{{ simulation_year }}-01-01' AS DATE) - INTERVAL (COALESCE(hwa.assigned_age, 32) * 365) DAY AS birth_date,

    -- Hire dates cover the calendar year in seeded order independent of level
    {{ distributed_hire_date('hwa.hire_sequence_num', simulation_year) }} AS hire_date,

    -- Use compensation from workforce needs with small variance for realism.
    -- Multipliers cycle 0.91..1.09 (mean exactly 1.00) so realized average
    -- comp matches new_hire_avg_compensation; the previous 0.9..1.08 cycle
    -- undershot the target by a systematic 1% (issue #384).
    -- When scale_new_hire_pay_by_hours is enabled, scale by the band's pay_factor.
    ROUND(
      hwa.new_hire_avg_compensation
      * (0.91 + (hwa.hire_sequence_num % 10) * 0.02)
      {% if scale_new_hire_pay_by_hours %}
      * COALESCE(hwa.assigned_pay_factor, 1.0)
      {% endif %}
    , 2) AS compensation_amount,

    hwa.assigned_weekly_hours AS scheduled_hours_per_week,
    hwa.assigned_annual_hours AS scheduled_annual_hours

  FROM hire_with_age hwa
),

hire_rows AS (
  SELECT
    nha.hire_sequence_num AS row_order,
    nha.employee_id,
    nha.employee_ssn,
    'hire' AS event_type,
    {{ simulation_year }} AS simulation_year,
    nha.hire_date AS effective_date,
    'New hire - Level ' || nha.level_id || ' employee at $' || CAST(ROUND(nha.compensation_amount, 0) AS VARCHAR) || ' annual compensation' AS event_details,
    nha.compensation_amount,
    NULL::DECIMAL(15,2) AS previous_compensation,
    NULL::DECIMAL(5,4) AS employee_deferral_rate,
    NULL::DECIMAL(5,4) AS prev_employee_deferral_rate,
    nha.employee_age,
    0.0 AS employee_tenure,
    nha.level_id,
    -- Age and tenure bands using centralized macros
    {{ assign_age_band('nha.employee_age') }} AS age_band,
    {{ assign_tenure_band('0') }} AS tenure_band,
    1.0 AS event_probability,
    'hire' AS event_category,
    nha.scheduled_hours_per_week,
    nha.scheduled_annual_hours,
    -- #1226: set only on acquired-group members; NULL marks an organic hire
    NULL::VARCHAR AS acquisition_id,
    NULL::VARCHAR AS donor_employee_id
  FROM new_hire_assignments nha
  {% if acquisitions_join_this_year %}
  UNION ALL BY NAME
  -- Acquired groups join on top of organic hiring and sort after it.
  SELECT
    {{ 2 ** 40 }} + ROW_NUMBER() OVER (ORDER BY acquisition.employee_id) AS row_order,
    acquisition.*
  FROM {{ ref('int_acquisition_hire_events') }} acquisition
  {% endif %}
)

SELECT * EXCLUDE (row_order)
FROM hire_rows
ORDER BY row_order
