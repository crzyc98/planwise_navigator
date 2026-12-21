{{
  config(
    materialized='incremental',
    unique_key=['employee_id', 'simulation_year'],
    incremental_strategy='delete+insert',
    on_schema_change='sync_all_columns',
    tags=['STATE_ACCUMULATION', 'BENEFIT_CALCULATION']
  )
}}

{% set simulation_year = var('simulation_year', 2025) | int %}
{% set scenario_id = var('scenario_id', 'default') %}

/*
  Employee 401(k) Contributions Calculator - IRS Compliant Version

  Calculates IRS-compliant 401(k) contributions with proper limit enforcement.
  No contributions will exceed IRS 402(g) limits ($23,500 base / $31,000 catch-up / $34,750 super catch-up).

  Key Features:
  - IRS limit enforcement using LEAST() function for compliance
  - SECURE 2.0 super catch-up for ages 60-63 ($11,250 vs $7,500)
  - Age-based limit determination (catch-up at age 50+, super catch-up at ages 60-63)
  - Full transparency with requested vs. capped amounts
  - Audit trail for all limit applications
  - Configurable limits via config_irs_limits seed

  Dependencies:
  - int_workforce_state_accumulator for workforce population and state
  - int_enrollment_state_accumulator for enrollment state
  - int_deferral_rate_state_accumulator for deferral rates (S042-01: Source of Truth Architecture Fix)
  - fct_yearly_events for contribution-window facts
  - config_irs_limits for IRS limit configuration
*/

WITH simulation_parameters AS (
    SELECT {{ simulation_year }} AS current_year
),

-- Get IRS contribution limits for the simulation year (with fallback to nearest available year)
irs_limits_exact AS (
    SELECT
        limit_year,
        base_limit,
        catch_up_limit,
        catch_up_age_threshold,
        super_catch_up_limit,
        super_catch_up_age_min,
        super_catch_up_age_max
    FROM {{ ref('config_irs_limits') }}
    WHERE limit_year = (SELECT current_year FROM simulation_parameters)
),

-- Fallback: If no exact match, use the closest year (latest available if simulation year is beyond seed data)
irs_limits_fallback AS (
    SELECT
        limit_year,
        base_limit,
        catch_up_limit,
        catch_up_age_threshold,
        super_catch_up_limit,
        super_catch_up_age_min,
        super_catch_up_age_max
    FROM {{ ref('config_irs_limits') }}
    WHERE NOT EXISTS (SELECT 1 FROM irs_limits_exact)
    ORDER BY ABS(limit_year - (SELECT current_year FROM simulation_parameters))
    LIMIT 1
),

irs_limits AS (
    SELECT * FROM irs_limits_exact
    UNION ALL
    SELECT * FROM irs_limits_fallback
),

-- FIX: Get the most recent deferral rate for each employee up to the current simulation year
-- This handles cases where rates are set in a prior year and carry forward.
deferral_rates_ranked AS (
    SELECT
        employee_id,
        current_deferral_rate,
        data_quality_flag,
        ROW_NUMBER() OVER (PARTITION BY employee_id ORDER BY simulation_year DESC) as rn
    FROM {{ ref('int_deferral_rate_state_accumulator') }}
    WHERE simulation_year <= (SELECT current_year FROM simulation_parameters)
      AND scenario_id = '{{ scenario_id }}'
),

deferral_rates AS (
    SELECT
        employee_id,
        COALESCE(current_deferral_rate, 0.0) AS deferral_rate,
        data_quality_flag AS source_quality
    FROM deferral_rates_ranked
    WHERE rn = 1
),

enrollment_state_ranked AS (
    SELECT
        employee_id,
        is_enrolled,
        ROW_NUMBER() OVER (
            PARTITION BY employee_id ORDER BY simulation_year DESC
        ) AS rn
    FROM {{ ref('int_enrollment_state_accumulator') }}
    WHERE simulation_year <= (SELECT current_year FROM simulation_parameters)
      AND scenario_id = '{{ scenario_id }}'
),

enrollment_state AS (
    SELECT
        employee_id,
        COALESCE(is_enrolled, FALSE) AS is_enrolled_flag
    FROM enrollment_state_ranked
    WHERE rn = 1
),

-- Feature 101: Same-year enroll → opt-out active-enrollment window.
-- The year-end deferral rate is 0 (post-opt-out), so recover the deferral rate
-- that was in effect during the enrollment window from the enrollment event payload,
-- mirroring int_deferral_rate_state_accumulator's parse.
enroll_optout_window AS (
    SELECT
        employee_id,
        MAX(CASE WHEN event_type = {{ evt_enrollment() }} THEN effective_date::DATE END) AS enroll_date,
        MAX(CASE WHEN event_type = {{ evt_enrollment_change() }}
                  AND LOWER(event_details) LIKE '%opt-out%' THEN effective_date::DATE END) AS opt_out_date,
        MAX(CASE WHEN event_type = {{ evt_enrollment() }}
                  THEN COALESCE(
                      CAST(NULLIF(REGEXP_EXTRACT(event_details, '([0-9]+\.?[0-9]*)%\s*deferral', 1), '') AS DECIMAL(6,4)) / 100.0,
                      0.06)
            END) AS enrollment_window_deferral_rate
    FROM {{ ref('fct_yearly_events') }}
    WHERE simulation_year = (SELECT current_year FROM simulation_parameters)
      AND {{ is_enrollment_event('event_type') }}
      AND employee_id IS NOT NULL
    GROUP BY employee_id
),

-- D2: use the same deterministic event selection as the rate accumulator.
current_year_deferral_changes AS (
  SELECT
    employee_id,
    plan_design_id,
    event_id,
    effective_date::DATE AS effective_date,
    prev_employee_deferral_rate,
    employee_deferral_rate
  FROM {{ ref('fct_yearly_events') }}
  WHERE simulation_year = {{ simulation_year }}
    AND scenario_id = '{{ scenario_id }}'
    AND event_type = {{ evt_deferral_change() }}
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY scenario_id, plan_design_id, employee_id, simulation_year
    ORDER BY effective_date DESC, event_id DESC
  ) = 1
),

-- Current-year rate changes in effective order. Match responses are dated Jan 1
-- and precede escalation: an escalation generated from the pre-response rate must
-- not set the rate in effect before it (the accumulator keeps the response rate).
current_year_rate_changes AS (
  SELECT
    employee_id,
    plan_design_id,
    effective_date::DATE AS effective_date,
    event_id,
    CASE
      WHEN LOWER(event_type) IN ('enrollment', 'benefit_enrollment')
        OR event_category = 'reenrollment_sweep' THEN 0
      WHEN event_type = 'deferral_match_response' THEN 1
      WHEN event_type = 'deferral_escalation' THEN 2
      ELSE 3
    END AS event_order,
    prev_employee_deferral_rate,
    CASE
      WHEN LOWER(event_type) IN ('enrollment', 'benefit_enrollment')
        OR event_category = 'reenrollment_sweep'
      THEN {{ enrollment_payload_deferral_rate() }}
      ELSE employee_deferral_rate
    END AS new_rate
  FROM {{ ref('fct_yearly_events') }}
  WHERE simulation_year = {{ simulation_year }}
    AND scenario_id = '{{ scenario_id }}'
    AND (LOWER(event_type) IN ('enrollment', 'benefit_enrollment')
      OR event_category = 'reenrollment_sweep'
      OR (event_type IN ('deferral_match_response', 'deferral_escalation', 'enrollment_change')
        AND employee_deferral_rate IS NOT NULL))
  UNION ALL
  SELECT employee_id, plan_design_id, effective_date, event_id, 4,
    prev_employee_deferral_rate, employee_deferral_rate
  FROM current_year_deferral_changes
),

prior_year_rates AS (
  SELECT employee_id, plan_design_id, current_deferral_rate
  FROM {{ ref('int_deferral_rate_state_accumulator') }}
  WHERE simulation_year < {{ simulation_year }}
    AND scenario_id = '{{ scenario_id }}'
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY employee_id, plan_design_id ORDER BY simulation_year DESC
  ) = 1
),

-- Canonical state owns actual earned pay and the year-end annual rate.
workforce_proration AS (
    SELECT
        workforce.employee_id,
        workforce.plan_design_id,
        {{ simulation_year }} AS simulation_year,
        workforce.current_compensation,
        workforce.prorated_annual_compensation,
        GREATEST(workforce.employee_hire_date::DATE, '{{ simulation_year }}-01-01'::DATE)
          AS employment_start_date,
        LEAST(COALESCE(workforce.termination_date::DATE, '{{ simulation_year }}-12-31'::DATE),
              '{{ simulation_year }}-12-31'::DATE)
          AS employment_end_date,
        GREATEST(0, DATEDIFF(
            'day',
            GREATEST(workforce.employee_hire_date::DATE, '{{ simulation_year }}-01-01'::DATE),
            LEAST(COALESCE(workforce.termination_date::DATE, '{{ simulation_year }}-12-31'::DATE),
                  '{{ simulation_year }}-12-31'::DATE)
        ) + 1) AS days_employed_in_year,
        workforce.employment_status,
        workforce.termination_date::DATE AS termination_date,
        workforce.employee_birth_date::DATE AS employee_birth_date,
        workforce.current_age AS current_age
    FROM {{ ref('int_workforce_state_accumulator') }} workforce
    WHERE workforce.scenario_id = '{{ scenario_id }}'
      AND workforce.simulation_year = {{ simulation_year }}
),

-- Feature 101: join the enrollment window and compute active-enrollment days,
-- the effective deferral rate, and the contribution base. prorated_annual_compensation
-- (employment-window comp) is intentionally left unchanged for all downstream consumers.
workforce_windowed AS (
    SELECT
        wf.*,
        COALESCE(enrollment.is_enrolled_flag, FALSE) AS is_enrolled_flag,
        COALESCE(dr.deferral_rate, 0.0) AS year_end_deferral_rate,
        COALESCE(dr.source_quality, 'default_zero') AS source_quality,
        (eo.enroll_date IS NOT NULL
            AND eo.opt_out_date IS NOT NULL
            AND eo.opt_out_date >= eo.enroll_date) AS is_same_year_enroll_optout,
        eo.enroll_date,
        eo.opt_out_date,
        eo.enrollment_window_deferral_rate,
        -- Active-enrollment days, bounded by termination / year-end (FR-003, FR-007)
        CASE
            WHEN eo.enroll_date IS NOT NULL
                 AND eo.opt_out_date IS NOT NULL
                 AND eo.opt_out_date >= eo.enroll_date
            THEN GREATEST(0,
                    DATEDIFF('day', eo.enroll_date,
                        LEAST(eo.opt_out_date,
                              COALESCE(wf.termination_date, ('{{ simulation_year }}-12-31')::DATE))) + 1)
            ELSE 0
        END AS active_enrollment_days
    FROM workforce_proration wf
    LEFT JOIN deferral_rates dr ON wf.employee_id = dr.employee_id
    LEFT JOIN enrollment_state enrollment
      ON wf.employee_id = enrollment.employee_id
    LEFT JOIN enroll_optout_window eo ON wf.employee_id = eo.employee_id
),

-- Offsets count days strictly before a change, bounded by the inclusive
-- employment window. Sorting by the original date preserves clamped ties.
rate_segments AS (
  SELECT
    wf.employee_id,
    wf.plan_design_id,
    wf.days_employed_in_year,
    COALESCE(rc.prev_employee_deferral_rate, py.current_deferral_rate, 0)
      AS starting_rate,
    LEAST(wf.days_employed_in_year, GREATEST(0,
      DATEDIFF('day', wf.employment_start_date, rc.effective_date))) AS start_day,
    CASE WHEN LEAD(rc.effective_date) OVER changes IS NOT NULL THEN
      LEAST(wf.days_employed_in_year, GREATEST(0,
        DATEDIFF('day', wf.employment_start_date,
          LEAD(rc.effective_date) OVER changes))) END AS next_day,
    ROW_NUMBER() OVER changes AS change_number,
    CASE WHEN LEAD(rc.effective_date) OVER changes IS NULL
      THEN wf.year_end_deferral_rate ELSE rc.new_rate END AS segment_rate
  FROM workforce_windowed wf
  JOIN current_year_rate_changes rc
    ON wf.employee_id = rc.employee_id AND wf.plan_design_id = rc.plan_design_id
  LEFT JOIN prior_year_rates py
    ON wf.employee_id = py.employee_id AND wf.plan_design_id = py.plan_design_id
  WINDOW changes AS (
    PARTITION BY wf.employee_id, wf.plan_design_id
    ORDER BY rc.effective_date, rc.event_order, rc.event_id
  )
),

time_weighted_rates AS (
  SELECT
    employee_id,
    plan_design_id,
    CAST(SUM(
      CASE WHEN change_number = 1
        THEN starting_rate::DECIMAL(18,12) * start_day ELSE 0 END
      + segment_rate::DECIMAL(18,12)
        * (COALESCE(next_day, days_employed_in_year) - start_day)
    ) / NULLIF(MAX(days_employed_in_year), 0) AS DECIMAL(18,12)) AS effective_rate
  FROM rate_segments
  GROUP BY employee_id, plan_design_id
),

rate_segment_windows AS (
  SELECT
    rs.employee_id,
    rs.plan_design_id,
    0 AS seg_order,
    wf.employment_start_date AS s,
    CAST(wf.employment_start_date + INTERVAL (rs.start_day - 1) DAY AS DATE) AS e,
    rs.starting_rate::DOUBLE AS rate
  FROM rate_segments rs
  JOIN workforce_windowed wf
    ON rs.employee_id = wf.employee_id AND rs.plan_design_id = wf.plan_design_id
  WHERE rs.change_number = 1 AND rs.start_day > 0
  UNION ALL
  SELECT
    rs.employee_id,
    rs.plan_design_id,
    rs.change_number AS seg_order,
    CAST(wf.employment_start_date + INTERVAL (rs.start_day) DAY AS DATE) AS s,
    CAST(wf.employment_start_date + INTERVAL (COALESCE(rs.next_day, rs.days_employed_in_year) - 1) DAY AS DATE) AS e,
    rs.segment_rate::DOUBLE AS rate
  FROM rate_segments rs
  JOIN workforce_windowed wf
    ON rs.employee_id = wf.employee_id AND rs.plan_design_id = wf.plan_design_id
  WHERE COALESCE(rs.next_day, rs.days_employed_in_year) > rs.start_day
),

rate_period_lists AS (
  SELECT
    employee_id,
    plan_design_id,
    LIST({'s': s, 'e': e, 'rate': rate} ORDER BY seg_order) AS rate_periods
  FROM rate_segment_windows
  GROUP BY employee_id, plan_design_id
),

contribution_inputs AS (
    SELECT
        workforce_windowed.*,
        tw.effective_rate,
        rpl.rate_periods,
        -- Catch-up eligibility is based on age attained by calendar-year end.
        COALESCE({{ simulation_year }} - YEAR(employee_birth_date), current_age)
          AS contribution_limit_age,
        -- Feature 101 takes precedence; otherwise use the timeline or unchanged carried rate.
        CASE WHEN is_same_year_enroll_optout
             THEN enrollment_window_deferral_rate
             WHEN tw.employee_id IS NOT NULL THEN tw.effective_rate
             ELSE year_end_deferral_rate
        END AS effective_deferral_rate,
        -- Contribution base: earned pay scaled to the enrolled share of employed days
        -- for enroll→opt-out, otherwise actual earned compensation.
        CASE WHEN is_same_year_enroll_optout
             THEN COALESCE(ROUND(prorated_annual_compensation * active_enrollment_days
                 / NULLIF(days_employed_in_year, 0), 2), 0)
             ELSE prorated_annual_compensation
        END AS contribution_base_compensation,
        CASE
            WHEN is_same_year_enroll_optout THEN 'enroll_optout_window'
            WHEN employment_status = 'terminated' OR termination_date IS NOT NULL THEN 'partial_year'
            ELSE 'full_year'
        END AS contribution_window_category
    FROM workforce_windowed
    LEFT JOIN time_weighted_rates tw USING (employee_id, plan_design_id)
    LEFT JOIN rate_period_lists rpl USING (employee_id, plan_design_id)
),


-- Calculate IRS-compliant contributions for ALL employees
employee_contributions AS (
    SELECT
        ci.employee_id,  -- Use contribution_inputs as primary source
        ci.plan_design_id,
        {{ simulation_year }} AS simulation_year,
        ci.current_age,
        ci.current_compensation,
        ci.prorated_annual_compensation,
        ci.employment_status,
        ci.is_enrolled_flag,
        ci.effective_deferral_rate AS effective_annual_deferral_rate,
        ci.effective_deferral_rate AS final_deferral_rate,
        ci.active_enrollment_days,
        ci.contribution_window_category,
        ci.employment_start_date,
        ci.employment_end_date,
        ci.is_same_year_enroll_optout,
        ci.enroll_date,
        ci.opt_out_date,
        ci.rate_periods,

        -- Calculate requested contribution amount (before IRS limits)
        ci.contribution_base_compensation * ci.effective_deferral_rate AS requested_contribution_amount,

        -- Determine applicable IRS limit based on age (SECURE 2.0: super catch-up for ages 60-63)
        {{ irs_402g_limit_for_age('ci.contribution_limit_age', 'il') }} AS applicable_irs_limit,

        -- Calculate IRS-compliant contribution amount using LEAST()
        LEAST(
            (ci.contribution_base_compensation * ci.effective_deferral_rate),
            {{ irs_402g_limit_for_age('ci.contribution_limit_age', 'il') }}
        ) AS annual_contribution_amount,

        -- Transparency and audit fields
        CASE
            WHEN (ci.contribution_base_compensation * ci.effective_deferral_rate) >
                 {{ irs_402g_limit_for_age('ci.contribution_limit_age', 'il') }}
            THEN true ELSE false
        END AS irs_limit_applied,

        -- Amount that was capped off due to IRS limits
        GREATEST(0,
            (ci.contribution_base_compensation * ci.effective_deferral_rate) -
            {{ irs_402g_limit_for_age('ci.contribution_limit_age', 'il') }}
        ) AS amount_capped_by_irs_limit,

        -- Age-based limit type for reporting (SECURE 2.0: super catch-up for ages 60-63)
        CASE
            WHEN ci.contribution_limit_age >= il.super_catch_up_age_min AND ci.contribution_limit_age <= il.super_catch_up_age_max
                THEN 'SUPER_CATCH_UP'
            WHEN ci.contribution_limit_age >= il.catch_up_age_threshold
                THEN 'CATCH_UP'
            ELSE 'BASE'
        END AS limit_type,

        -- Set contribution base (Feature 101: active-enrollment-window base for
        -- same-year enroll→opt-out employees; employment-prorated comp otherwise).
        -- Used for contributions AND employer match (match reads this column).
        ci.contribution_base_compensation AS total_contribution_base_compensation,
        -- Basic contribution metrics (updated to use IRS-compliant amount)
        1 AS number_of_contribution_periods,
        365 AS total_contribution_days,
        -- Average per paycheck computed after deriving total periods
        0.0 AS average_per_paycheck_contribution,
        -- Pay periods prorated by compensation ratio relative to full-year comp
        CAST(ROUND(
            CASE WHEN COALESCE(ci.current_compensation, 0) > 0 THEN
                26 * LEAST(1.0, GREATEST(0.0, COALESCE(ci.prorated_annual_compensation, 0.0) / NULLIF(ci.current_compensation, 0)))
            ELSE 26 END
        ) AS INTEGER) AS total_pay_periods_with_contributions,
        CAST('{{ simulation_year }}-01-01' AS DATE) AS first_contribution_date,
        COALESCE(ci.termination_date, CAST('{{ simulation_year }}-12-31' AS DATE)) AS last_contribution_date,
        -- FIX: Should be 'partial_year' for terminated employees, 'full_year' for active
        CASE
            WHEN ci.employment_status = 'terminated' OR ci.termination_date IS NOT NULL THEN 'partial_year'
            ELSE 'full_year'
        END AS contribution_duration_category,
        CASE
            WHEN (ci.contribution_base_compensation * ci.effective_deferral_rate) >
                 {{ irs_402g_limit_for_age('ci.contribution_limit_age', 'il') }}
            THEN 'IRS_LIMITED'
            ELSE 'NORMAL'
        END AS contribution_quality_flag,
        CURRENT_TIMESTAMP AS calculated_at,
        'E036_single_source_deferral_rate_fixed' AS calculation_source,
        ci.source_quality AS deferral_rate_source_quality
    FROM contribution_inputs ci
    CROSS JOIN irs_limits il  -- Cross join since we only have one row of limits
    WHERE ci.employee_id IS NOT NULL  -- Include all employees regardless of status
),

-- Final output with IRS-compliant contributions and audit trail
final_contributions AS (
    SELECT
        employee_id,
        plan_design_id,
        simulation_year,
        current_age,
        -- IRS-compliant contribution amounts
        annual_contribution_amount,  -- This is now IRS-capped
        effective_annual_deferral_rate,
        total_contribution_base_compensation,
        number_of_contribution_periods,
        total_contribution_days,
        CASE WHEN total_pay_periods_with_contributions > 0
             THEN annual_contribution_amount / total_pay_periods_with_contributions
             ELSE annual_contribution_amount END AS average_per_paycheck_contribution,
        total_pay_periods_with_contributions,
        first_contribution_date,
        last_contribution_date,
        current_compensation,
        prorated_annual_compensation,
        employment_status,
        is_enrolled_flag,
        final_deferral_rate,
        contribution_duration_category,
        -- Feature 101: active-enrollment-window audit fields
        active_enrollment_days,
        contribution_window_category,
        employment_start_date,
        employment_end_date,
        is_same_year_enroll_optout,
        enroll_date,
        opt_out_date,
        rate_periods,
        contribution_quality_flag,
        -- Temporary compatibility alias for downstream tools/scripts
        -- DEPRECATE after 2025-09-30
        contribution_quality_flag AS data_quality_flag,
        calculated_at,
        calculation_source,
        deferral_rate_source_quality,
        -- IRS compliance and transparency fields
        requested_contribution_amount,      -- Original amount before IRS limits
        applicable_irs_limit,              -- Age-appropriate IRS limit
        irs_limit_applied,                 -- Boolean flag for limit enforcement
        amount_capped_by_irs_limit,        -- Amount that was reduced
        limit_type
    FROM employee_contributions
)

SELECT *
FROM (
  SELECT
    fc.*,
    ROW_NUMBER() OVER (PARTITION BY fc.employee_id, fc.simulation_year ORDER BY fc.employee_id) AS rn
  FROM final_contributions fc
)
WHERE rn = 1

{% if is_incremental() %}
    -- Incremental processing - only include current simulation year
    AND simulation_year = {{ simulation_year }}
{% endif %}
-- ORDER BY removed to avoid CTAS ordering issues on some adapters

/*
  IRS Compliance Notes:
  - All contributions are capped at IRS 402(g) limits
  - Age-based catch-up contributions supported (age 50+)
  - Full transparency with requested vs. capped amounts
  - Configurable limits via config_irs_limits seed
  - Zero tolerance for IRS limit violations
  - Complete audit trail for compliance reporting
*/
