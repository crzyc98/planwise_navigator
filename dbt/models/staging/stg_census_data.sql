{{ config(
    materialized='table',
    contract={
        "enforced": var('enforce_contracts', true)
    },
    tags=['FOUNDATION']
) }}

-- Standardize raw census data column names to PlanWise Navigator's canonical schema.
-- Handles multiple possible raw column names via COALESCE() where necessary.
-- **DEDUPLICATION**: Removes duplicate employee_ids, keeping most recent hire date.
-- See stg_census_duplicates_audit for full duplicate tracking and data quality monitoring.

-- Schema scaffold: ensures all optional DC plan columns exist with proper types
-- The WHERE false clause adds columns to schema without adding rows
WITH schema_scaffold AS (
  {{ census_schema_scaffold() }}
),

-- Combine actual parquet data with schema scaffold using UNION ALL BY NAME
-- This ensures missing columns get NULL values instead of binding errors
parquet_with_schema AS (
  SELECT * FROM read_parquet('{{ (var("census_parquet_path") | string) | replace("'", "''") }}')
  UNION ALL BY NAME
  SELECT * FROM schema_scaffold
),

raw_data AS (
  SELECT
      employee_id,
      -- Synthesize a deterministic placeholder SSN from employee_id when the
      -- census omits employee_ssn (it's optional in source files — see
      -- census_schema.py — but the contract below requires a non-null value).
      -- Kept below the 900000000 range used by new-hire event SSN generation
      -- (int_hiring_events.sql) so census-derived and simulation-generated
      -- SSNs never collide.
      COALESCE(
          employee_ssn,
          'SSN-' || LPAD(CAST(ABS(PLANALIGN_HASH(employee_id)) % 900000000 AS VARCHAR), 9, '0')
      ) AS employee_ssn,
      TRY_CAST(employee_birth_date AS DATE) AS employee_birth_date,
      TRY_CAST(employee_hire_date AS DATE) AS employee_hire_date,
      TRY_CAST(employee_termination_date AS DATE) AS employee_termination_date,
      CAST(employee_gross_compensation AS DOUBLE) AS employee_gross_compensation,
      active,

      -- Preserve source compensation; comp_data applies the configured pay basis.
      CAST(employee_gross_compensation AS DOUBLE) AS raw_plan_year_compensation,

      -- DC plan fields (now safely available via schema scaffold)
      {{ stable_decimal('employee_capped_compensation', 12, 2) }} AS employee_capped_compensation,
      {{ stable_decimal('employee_deferral_rate', 7, 5) }} AS employee_deferral_rate,
      {{ stable_decimal('employee_contribution', 12, 2) }} AS employee_contribution,
      {{ stable_decimal('pre_tax_contribution', 12, 2) }} AS pre_tax_contribution,
      {{ stable_decimal('roth_contribution', 12, 2) }} AS roth_contribution,
      {{ stable_decimal('after_tax_contribution', 12, 2) }} AS after_tax_contribution,
      {{ stable_decimal('employer_core_contribution', 12, 2) }} AS employer_core_contribution,
      {{ stable_decimal('employer_match_contribution', 12, 2) }} AS employer_match_contribution,
      TRY_CAST(eligibility_entry_date AS DATE) AS eligibility_entry_date,

      -- Scheduled weekly hours: NULL means full-time (40 hrs/wk assumed downstream)
      TRY_CAST(scheduled_hours_per_week AS DECIMAL(5,2)) AS scheduled_hours_per_week,

      -- Hourly pay inputs (#1230): a given hourly rate, or all paid hours in
      -- the census year. Either may be absent; see hourly_rates below.
      TRY_CAST(hourly_rate AS DOUBLE) AS hourly_rate,
      TRY_CAST(hours_worked AS DOUBLE) AS hours_worked,

      -- Per-employee auto-escalation opt-out (issue #316). Defaults to FALSE
      -- (employee participates in auto-escalation) when absent from the census.
      COALESCE(CAST(auto_escalation_opt_out AS BOOLEAN), FALSE) AS auto_escalation_opt_out,

      -- Per-employee plan eligibility override (Feature 103). Lenient coercion:
      -- an unrecognized value → NULL → eligible (non-fatal, clarify 2026-06-29).
      -- NULL is preserved (NOT defaulted to FALSE) so "unspecified" stays distinct
      -- from an explicit eligible/ineligible flag downstream.
      TRY_CAST(eligibility_override AS BOOLEAN) AS eligibility_override,

      -- **FIX**: Add row_number for deduplication - prefer most recent hire_date
      ROW_NUMBER() OVER (
          PARTITION BY employee_id
          ORDER BY TRY_CAST(employee_hire_date AS DATE) DESC, employee_gross_compensation DESC
      ) AS rn

  FROM parquet_with_schema
),

-- Census year and census plan year (macros/utils/census_plan_calendar.sql).
{{ census_plan_calendar('raw_data') }},

-- A row marked inactive with no termination date left before the census was
-- taken (#1249). Give it the census as-of date the analyst confirmed at import
-- (census_as_of_date), or the census plan-year end when none was stored, as an
-- imputed termination date (never before its hire date) so it leaves the
-- starting workforce, and flag it. "Inactive" matches Studio's census reports (census_schema
-- active_filter_sql): a NULL flag or a true alias counts as active. Studio's
-- import already rejects other values and stores the column as BOOLEAN.
{% set census_as_of_date = var('census_as_of_date', none) %}
{% set active_true_aliases = ['y', 'yes', 'true', 't', '1', '1.0', 'active', 'enrolled', 'eligible', 'employed'] %}
census_rows AS (
  SELECT r.* EXCLUDE (inactive_without_date) REPLACE (
      COALESCE(r.employee_termination_date, CASE WHEN r.inactive_without_date
        THEN GREATEST(
          {%- if census_as_of_date %} CAST('{{ (census_as_of_date | string) | replace("'", "''") }}' AS DATE)
          {%- else %} pc.plan_end{% endif %}, r.employee_hire_date) END) AS employee_termination_date
    ),
    r.inactive_without_date AS termination_date_imputed
  FROM (
    SELECT *,
      employee_termination_date IS NULL AND active IS NOT NULL
        AND LOWER(TRIM(CAST(active AS VARCHAR))) NOT IN ('{{ active_true_aliases | join("', '") }}')
        AS inactive_without_date
    FROM raw_data
  ) r
  CROSS JOIN plan_calendar pc
),

-- Census compensation defaults to earnings; annual_rate is an explicit opt-in.
{% set census_pay_basis = var('census_pay_basis', 'earnings') %}
{% if census_pay_basis not in ['annual_rate', 'earnings'] %}
  {{ exceptions.raise_compiler_error('census_pay_basis must be annual_rate or earnings') }}
{% endif %}
{% if census_pay_basis == 'earnings' %}
-- Preserve census-year earnings and infer annual rates for active census-year hires.
earnings_days AS (
  SELECT r.*,
    YEAR(r.employee_hire_date) = YEAR(c.year_start) AND r.employee_termination_date IS NULL AS census_year_active_hire,
    DATE_DIFF('day', c.year_start, c.year_end) AS days_in_year,
    GREATEST(0, DATE_DIFF('day', GREATEST(r.employee_hire_date, c.year_start),
      LEAST(COALESCE(r.employee_termination_date, c.year_end - INTERVAL 1 DAY),
        c.year_end - INTERVAL 1 DAY)) + 1) AS days_employed
  FROM census_rows r CROSS JOIN census_calendar c
  WHERE r.rn = 1
),
earnings_rates AS (
  SELECT *, CASE WHEN census_year_active_hire
      AND days_employed >= {{ var('census_pay_min_days', 30) }}
      AND employee_gross_compensation > 0
    THEN employee_gross_compensation * days_in_year / days_employed
    END AS qualifying_rate
  FROM earnings_days
),
comp_data AS (
  SELECT *, employee_gross_compensation AS computed_plan_year_compensation,
    CASE WHEN census_year_active_hire
      THEN COALESCE(qualifying_rate, MEDIAN(qualifying_rate) OVER (), employee_gross_compensation)
      ELSE employee_gross_compensation
    END AS employee_annualized_compensation
  FROM earnings_rates
),
{% else %}
-- Plan year proration and active-days calculation
-- In annual_rate mode, gross compensation is treated as an annual salary rate.
-- This CTE computes the employee's active window within the plan year to derive days_active_in_year,
-- which is used downstream to calculate plan-year compensation (prorated portion of the annual rate).
annualized_data AS (
  SELECT
      r.*,
      -- Plan year boundaries
      pc.plan_start,
      pc.plan_end,

      -- Compute effective active window within the plan year
      GREATEST(r.employee_hire_date, pc.plan_start) AS active_start,
      LEAST(COALESCE(r.employee_termination_date, pc.plan_end), pc.plan_end) AS active_end,

      -- Days active in plan year (0 if no overlap)
      CASE
        WHEN r.employee_hire_date > pc.plan_end
          OR (r.employee_termination_date IS NOT NULL AND r.employee_termination_date < pc.plan_start)
        THEN 0
        ELSE GREATEST(0, DATE_DIFF('day',
                   GREATEST(r.employee_hire_date, pc.plan_start),
                   LEAST(COALESCE(r.employee_termination_date, pc.plan_end), pc.plan_end)
               ) + 1)
      END AS days_active_in_year

  FROM census_rows r
  CROSS JOIN plan_calendar pc
  WHERE r.rn = 1
),

-- Derive two compensation fields from the annual salary rate:
--   1. computed_plan_year_compensation: prorated amount for the active portion of the plan year
--      (annual rate * days_active_in_year / days_in_plan_year). Equals 0 when employee has no plan-year overlap.
--   2. employee_annualized_compensation: full-year equivalent salary rate, equal to
--      employee_gross_compensation in annual_rate mode.
comp_data AS (
  SELECT
    ad.*,
    -- Plan-year compensation: prorated by active days in the plan year
    CASE
      WHEN ad.days_active_in_year = 0 THEN 0.0
      ELSE ad.employee_gross_compensation * (ad.days_active_in_year / DATE_DIFF('day',
        MAKE_DATE(YEAR(ad.plan_start), 1, 1), MAKE_DATE(YEAR(ad.plan_start) + 1, 1, 1)))
    END AS computed_plan_year_compensation,
    -- Annualized compensation: the full-year salary rate (equals gross in annual_rate mode)
    ad.employee_gross_compensation AS employee_annualized_compensation
  FROM annualized_data ad
),

{% endif %}

-- One hourly rate per person (#1230), from the first column the row fills:
--   hourly_rate               as given (preferred: unaffected by overtime and bonuses)
--   hours_worked              census-year pay / all paid hours in the census year
--   scheduled_hours_per_week  annual rate / (weekly hours * 52)
-- No column means not hourly: the rate is NULL. Hours are never inferred. A
-- rate outside the plausible range keeps the person but leaves the rate NULL,
-- with source 'out_of_bounds'.
hourly_rate_candidates AS (
  SELECT *,
    CASE
      WHEN hourly_rate IS NOT NULL THEN 'hourly_rate'
      WHEN hours_worked IS NOT NULL THEN 'hours_worked'
      WHEN scheduled_hours_per_week IS NOT NULL THEN 'scheduled_hours_per_week'
    END AS hourly_rate_basis,
    CASE
      WHEN hourly_rate IS NOT NULL THEN hourly_rate
      WHEN hours_worked IS NOT NULL
        THEN computed_plan_year_compensation / NULLIF(hours_worked, 0)
      WHEN scheduled_hours_per_week IS NOT NULL
        THEN employee_annualized_compensation / NULLIF(scheduled_hours_per_week * 52, 0)
    END AS candidate_hourly_rate
  FROM comp_data
),
hourly_rates AS (
  SELECT *,
    CASE WHEN candidate_hourly_rate BETWEEN {{ var('census_hourly_rate_min') }}
        AND {{ var('census_hourly_rate_max') }}
      THEN candidate_hourly_rate
    END AS census_hourly_rate,
    CASE
      WHEN candidate_hourly_rate BETWEEN {{ var('census_hourly_rate_min') }}
        AND {{ var('census_hourly_rate_max') }} THEN hourly_rate_basis
      WHEN hourly_rate_basis IS NOT NULL THEN 'out_of_bounds'
    END AS census_hourly_rate_source
  FROM hourly_rate_candidates
),

-- Derive scheduled_annual_hours (exact DOUBLE) and display scheduled_hours_per_week
-- from hours_worked when scheduled_hours_per_week is absent. Runs after hourly_rates
-- so census_hourly_rate precedence is unchanged.
-- - hours_worked <= 0 for non-census-year rows is treated as missing (salaried/exempt),
--   matching hourly_rates (NULLIF(hours_worked, 0)).
-- - Active census-year hires with >= census_pay_min_days and hours_worked > 0 are
--   annualized by days_in_year / days_employed (capped at 2,080 hrs/yr); shorter or
--   0-hour census-year hires fall back to the median qualifying hire schedule.
hours_schedule_days AS (
  SELECT
    hr.*,
    CAST(YEAR(c.year_start) AS INTEGER) AS census_year,
    YEAR(hr.employee_hire_date) = YEAR(c.year_start)
      AND hr.employee_termination_date IS NULL AS hours_census_year_active_hire,
    DATE_DIFF('day', c.year_start, c.year_end) AS hours_days_in_year,
    GREATEST(0, DATE_DIFF('day',
      GREATEST(hr.employee_hire_date, c.year_start),
      LEAST(COALESCE(hr.employee_termination_date, c.year_end - INTERVAL 1 DAY),
        c.year_end - INTERVAL 1 DAY)
    ) + 1) AS hours_days_employed
  FROM hourly_rates hr
  CROSS JOIN census_calendar c
),
hours_schedule_rates AS (
  SELECT
    hsd.*,
    CASE
      WHEN hsd.scheduled_hours_per_week IS NULL
        AND hsd.hours_worked IS NOT NULL
        AND hsd.hours_worked > 0
        AND hsd.hours_census_year_active_hire
        AND hsd.hours_days_employed >= {{ var('census_pay_min_days', 30) }}
      THEN LEAST(2080.0, GREATEST(0.0,
        hsd.hours_worked * hsd.hours_days_in_year / hsd.hours_days_employed
      ))
    END AS qualifying_annualized_hours
  FROM hours_schedule_days hsd
),
hours_schedule_resolved AS (
  SELECT
    hsr.*,
    CASE
      WHEN hsr.scheduled_hours_per_week IS NOT NULL
        THEN CAST(hsr.scheduled_hours_per_week AS DOUBLE) * 52.0
      WHEN hsr.hours_worked IS NULL THEN NULL::DOUBLE
      WHEN hsr.hours_census_year_active_hire THEN
        COALESCE(
          hsr.qualifying_annualized_hours,
          MEDIAN(hsr.qualifying_annualized_hours) OVER (),
          CASE WHEN hsr.hours_worked > 0 THEN LEAST(2080.0, hsr.hours_worked) ELSE NULL::DOUBLE END
        )
      WHEN hsr.hours_worked <= 0 THEN NULL::DOUBLE
      ELSE LEAST(2080.0, hsr.hours_worked)
    END AS derived_annual_hours
  FROM hours_schedule_rates hsr
),
hours_schedule AS (
  SELECT
    hsr.* EXCLUDE (scheduled_hours_per_week, hours_census_year_active_hire,
      hours_days_in_year, hours_days_employed, qualifying_annualized_hours, derived_annual_hours),
    CASE
      WHEN hsr.scheduled_hours_per_week IS NOT NULL THEN hsr.scheduled_hours_per_week
      WHEN hsr.derived_annual_hours IS NULL THEN NULL::DECIMAL(5,2)
      ELSE CAST(ROUND(hsr.derived_annual_hours / 52.0, 2) AS DECIMAL(5,2))
    END AS scheduled_hours_per_week,
    hsr.derived_annual_hours AS scheduled_annual_hours,
    CASE
      WHEN hsr.scheduled_hours_per_week IS NOT NULL THEN 'scheduled_hours_per_week'
      WHEN hsr.derived_annual_hours IS NULL THEN NULL::VARCHAR
      WHEN hsr.hours_census_year_active_hire
        AND hsr.qualifying_annualized_hours IS NOT NULL THEN 'hours_worked_annualized'
      WHEN hsr.hours_census_year_active_hire THEN 'hours_worked_hire_median'
      ELSE 'hours_worked_full_year'
    END AS scheduled_hours_source
  FROM hours_schedule_resolved hsr
),

-- Calculate eligibility and enrollment fields
eligibility_data AS (
  SELECT
      ad.*,
      {{ require_number(var('eligibility_waiting_period_days', 30), 'eligibility_waiting_period_days') }} AS waiting_period_days,
      -- Calculate eligibility date: hire date + waiting period
      -- Use DATE_ADD for DuckDB compatibility
      CAST(DATE_ADD(ad.employee_hire_date, INTERVAL {{ require_number(var('eligibility_waiting_period_days', 30), 'eligibility_waiting_period_days') }} DAY) AS DATE) AS employee_eligibility_date,
      -- Determine current eligibility status based on eligibility date vs census year end
      CASE
          WHEN CAST(DATE_ADD(ad.employee_hire_date, INTERVAL {{ require_number(var('eligibility_waiting_period_days', 30), 'eligibility_waiting_period_days') }} DAY) AS DATE) <= (SELECT plan_end FROM plan_calendar)
          THEN 'eligible'
          ELSE 'pending'
      END AS current_eligibility_status,
      -- Set enrollment date to end of census year only if employee has positive deferral rate
      CASE
          WHEN ad.employee_deferral_rate > 0
          THEN (SELECT plan_end FROM plan_calendar)
          ELSE NULL
      END AS employee_enrollment_date
  FROM hours_schedule ad
)

-- **FIX**: Select only the first occurrence of each employee_id after deduplication
SELECT
    employee_id,
    employee_ssn,
    employee_birth_date,
    employee_hire_date,
    employee_termination_date,
    termination_date_imputed,
    employee_gross_compensation,
    active,
    computed_plan_year_compensation AS employee_plan_year_compensation,
    employee_annualized_compensation,
    employee_capped_compensation,
    employee_deferral_rate,
    employee_contribution,
    pre_tax_contribution,
    roth_contribution,
    after_tax_contribution,
    employer_core_contribution,
    employer_match_contribution,
    eligibility_entry_date,
    scheduled_hours_per_week,
    scheduled_annual_hours,
    scheduled_hours_source,
    hours_worked,
    census_year,
    census_hourly_rate,
    census_hourly_rate_source,
    employee_eligibility_date,
    waiting_period_days,
    current_eligibility_status,
    employee_enrollment_date,
    auto_escalation_opt_out,
    eligibility_override
FROM eligibility_data
