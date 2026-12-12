{{ config(
    severity='error',
    tags=['data_quality', 'employer_contributions', 'eligibility']
) }}

{% set scenario_id = var('scenario_id', 'default') %}
{% set employer_match_config = var('employer_match', {}) or {} %}
{% set match_eligibility = employer_match_config.get('eligibility') or {} %}
{% set match_hired_on_or_after = require_optional_iso_date(
    match_eligibility.get('hired_on_or_after', none),
    'employer_match.eligibility.hired_on_or_after'
) %}

/*
  When employer_match.eligibility.hired_on_or_after is configured,
  no employee hired before the cutoff (or with a NULL hire date) may be marked
  match-eligible or receive a positive employer match contribution. No-op when
  hired_on_or_after is unset (#1425).
*/
{% if match_hired_on_or_after is not none %}
SELECT
  snapshot.employee_id,
  snapshot.simulation_year,
  snapshot.employee_hire_date,
  snapshot.eligible_for_match,
  snapshot.employer_match_amount,
  CAST('{{ match_hired_on_or_after }}' AS DATE) AS match_hired_on_or_after
FROM {{ ref('fct_workforce_snapshot') }} snapshot
WHERE snapshot.scenario_id = '{{ scenario_id }}'
  -- Only the year being built: earlier years may have run under another cutoff.
  AND snapshot.simulation_year = {{ var('simulation_year', 2025) }}
  AND (
    snapshot.employee_hire_date IS NULL
    OR CAST(snapshot.employee_hire_date AS DATE) < CAST('{{ match_hired_on_or_after }}' AS DATE)
  )
  AND (
    snapshot.eligible_for_match
    OR COALESCE(snapshot.employer_match_amount, 0) > 0
  )
{% else %}
SELECT
  snapshot.employee_id,
  snapshot.simulation_year,
  snapshot.employee_hire_date,
  snapshot.eligible_for_match,
  snapshot.employer_match_amount,
  CAST(NULL AS DATE) AS match_hired_on_or_after
FROM {{ ref('fct_workforce_snapshot') }} snapshot
WHERE FALSE
{% endif %}
