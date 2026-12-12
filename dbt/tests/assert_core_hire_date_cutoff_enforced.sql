{{ config(
    severity='error',
    tags=['data_quality', 'employer_contributions', 'eligibility']
) }}

{% set scenario_id = var('scenario_id', 'default') %}
{% set employer_core_config = var('employer_core_contribution', {}) %}
{% set core_eligibility = employer_core_config.get('eligibility', {}) %}
{% set core_hired_on_or_after_raw = core_eligibility.get('hired_on_or_after', none) %}
{% if core_hired_on_or_after_raw is not none and (core_hired_on_or_after_raw | string | trim) != '' %}
  {% set core_hired_on_or_after = core_hired_on_or_after_raw | string | trim %}
  {% if core_hired_on_or_after | length != 10
        or core_hired_on_or_after[4:5] != '-'
        or core_hired_on_or_after[7:8] != '-'
        or not (core_hired_on_or_after[0:4] ~ core_hired_on_or_after[5:7] ~ core_hired_on_or_after[8:10]).isdigit() %}
    {{ exceptions.raise_compiler_error("employer_core_contribution.eligibility.hired_on_or_after must be an ISO date (YYYY-MM-DD)") }}
  {% endif %}
{% else %}
  {% set core_hired_on_or_after = none %}
{% endif %}

/*
  When employer_core_contribution.eligibility.hired_on_or_after is configured,
  no employee hired before the cutoff (or with a NULL hire date) may be marked
  core-eligible or receive a positive employer core contribution. No-op when
  hired_on_or_after is unset (#1424).
*/
{% if core_hired_on_or_after is not none %}
SELECT
  snapshot.employee_id,
  snapshot.simulation_year,
  snapshot.employee_hire_date,
  snapshot.eligible_for_core,
  snapshot.employer_core_amount,
  CAST('{{ core_hired_on_or_after }}' AS DATE) AS core_hired_on_or_after
FROM {{ ref('fct_workforce_snapshot') }} snapshot
WHERE snapshot.scenario_id = '{{ scenario_id }}'
  -- Only the year being built: earlier years may have run under another cutoff.
  AND snapshot.simulation_year = {{ var('simulation_year', 2025) }}
  AND (
    snapshot.employee_hire_date IS NULL
    OR CAST(snapshot.employee_hire_date AS DATE) < CAST('{{ core_hired_on_or_after }}' AS DATE)
  )
  AND (
    snapshot.eligible_for_core
    OR COALESCE(snapshot.employer_core_amount, 0) > 0
  )
{% else %}
SELECT
  snapshot.employee_id,
  snapshot.simulation_year,
  snapshot.employee_hire_date,
  snapshot.eligible_for_core,
  snapshot.employer_core_amount,
  CAST(NULL AS DATE) AS core_hired_on_or_after
FROM {{ ref('fct_workforce_snapshot') }} snapshot
WHERE FALSE
{% endif %}
