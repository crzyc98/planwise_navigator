{{ config(
    severity='error',
    tags=['data_quality', 'employer_contributions', 'eligibility']
) }}

{% set scenario_id = var('scenario_id', 'default') %}
{% set simulation_year = var('simulation_year', 2025) | int %}
{% set employer_core_config = var('employer_core_contribution', {}) or {} %}
{% set employer_core_enabled = var('employer_core_enabled', employer_core_config.get('enabled', true)) %}
{% set employer_core_status = var('employer_core_status', employer_core_config.get('status', 'flat')) %}
{% set core_run_disabled = (not employer_core_enabled) or (employer_core_status == 'none') %}

{% set employer_match_enabled = var('employer_match_enabled', true) %}
{% set employer_match_status = var('employer_match_status', 'deferral_based') %}
{% set match_run_disabled = (not employer_match_enabled) or (employer_match_status == 'none') %}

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

/*
  When core or match is switched off run-wide (including core_status: none) or
  set to family: none for a plan design (#1430), every affected employee in the
  year being built must be recorded as ineligible with reason 'design_excluded'
  and receive $0. Scoped to the current simulation_year so databases retaining
  earlier years built under other configs still pass.
*/
{% if core_run_disabled or core_excluded_designs or match_run_disabled or match_excluded_designs %}
WITH snapshot_with_reasons AS (
  SELECT
    snapshot.employee_id,
    snapshot.plan_design_id,
    snapshot.simulation_year,
    snapshot.eligible_for_core,
    elig.core_eligibility_reason,
    COALESCE(snapshot.employer_core_amount, 0) AS employer_core_amount,
    snapshot.eligible_for_match,
    elig.match_eligibility_reason,
    COALESCE(snapshot.employer_match_amount, 0) AS employer_match_amount
  FROM {{ ref('fct_workforce_snapshot') }} snapshot
  LEFT JOIN {{ ref('int_employer_eligibility') }} elig
    ON elig.employee_id = snapshot.employee_id
   AND elig.plan_design_id = snapshot.plan_design_id
   AND elig.simulation_year = snapshot.simulation_year
   AND elig.scenario_id = snapshot.scenario_id
  WHERE snapshot.scenario_id = '{{ scenario_id }}'
    AND snapshot.simulation_year = {{ simulation_year }}
)
{% set blocks = [] %}
{% if core_run_disabled or core_excluded_designs %}
  {% set core_block %}
SELECT
  employee_id,
  plan_design_id,
  simulation_year,
  'core_design_excluded_violation' AS violation_type
FROM snapshot_with_reasons
WHERE {% if core_run_disabled %}TRUE{% else %}plan_design_id IN ('{{ core_excluded_designs | join("', '") }}'){% endif %}
  AND (
    eligible_for_core
    OR core_eligibility_reason IS DISTINCT FROM 'design_excluded'
    OR employer_core_amount <> 0
  )
  {% endset %}
  {% do blocks.append(core_block) %}
{% endif %}
{% if match_run_disabled or match_excluded_designs %}
  {% set match_block %}
SELECT
  employee_id,
  plan_design_id,
  simulation_year,
  'match_design_excluded_violation' AS violation_type
FROM snapshot_with_reasons
WHERE {% if match_run_disabled %}TRUE{% else %}plan_design_id IN ('{{ match_excluded_designs | join("', '") }}'){% endif %}
  AND (
    eligible_for_match
    OR match_eligibility_reason IS DISTINCT FROM 'design_excluded'
    OR employer_match_amount <> 0
  )
  {% endset %}
  {% do blocks.append(match_block) %}
{% endif %}
{{ blocks | join('\nUNION ALL\n') }}
{% else %}
SELECT
  snapshot.employee_id,
  snapshot.plan_design_id,
  snapshot.simulation_year,
  CAST(NULL AS VARCHAR) AS violation_type
FROM {{ ref('fct_workforce_snapshot') }} snapshot
LEFT JOIN {{ ref('int_employer_eligibility') }} elig
  ON elig.employee_id = snapshot.employee_id
 AND elig.simulation_year = snapshot.simulation_year
WHERE FALSE
{% endif %}
