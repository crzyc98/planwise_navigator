{% macro get_auto_enrollment_scope() %}
  {{ return(var('auto_enrollment_scope', 'all_eligible_employees')) }}
{% endmacro %}

{% macro get_hire_date_cutoff() %}
  {% set validated = require_optional_iso_date(
    var('auto_enrollment_hire_date_cutoff', '2020-01-01'),
    'auto_enrollment_hire_date_cutoff'
  ) %}
  {{ return(validated if validated is not none else '2020-01-01') }}
{% endmacro %}

{% macro is_eligible_for_auto_enrollment(hire_date_column, simulation_year_value) %}
  {% set scope = get_auto_enrollment_scope() %}
  {{ is_eligible_for_auto_enrollment_scope(
    hire_date_column, simulation_year_value, "'" ~ scope ~ "'"
  ) }}
{% endmacro %}

{#
  Hire-date cutoff applies in every simulated year, for both scopes.
  new_hires_only additionally requires, after the first simulated year, that the
  employee was hired, or first became plan eligible, in the simulated year.
  Pass eligibility_effective_date for the latter: its year always agrees with
  is_plan_eligible. plan_eligibility_date can fall in an earlier year, because it
  ignores the minimum age with immediate entry and uses the birth date otherwise.
  Always TRUE or FALSE (never NULL) for missing dates: callers negate the result.
#}
{% macro is_eligible_for_auto_enrollment_scope(hire_date_column, simulation_year_value, scope_expression, first_eligible_date_column=none) %}
  {% set cutoff = get_hire_date_cutoff() %}
  {% set start_year = var('start_year', 2025) | int %}

  CASE
    WHEN {{ scope_expression }} = 'new_hires_only' THEN
      {{ hire_date_column }} IS NOT NULL
      AND CAST({{ hire_date_column }} AS DATE) >= CAST('{{ cutoff }}' AS DATE)
      AND (
        {{ simulation_year_value }} = {{ start_year }}
        OR EXTRACT(YEAR FROM {{ hire_date_column }}) = {{ simulation_year_value }}
        {% if first_eligible_date_column is not none %}
        OR COALESCE(EXTRACT(YEAR FROM {{ first_eligible_date_column }}) = {{ simulation_year_value }}, FALSE)
        {% endif %}
      )
    WHEN {{ scope_expression }} = 'all_eligible_employees' THEN
      {{ hire_date_column }} IS NOT NULL
      AND CAST({{ hire_date_column }} AS DATE) >= CAST('{{ cutoff }}' AS DATE)
    ELSE FALSE
  END
{% endmacro %}

{% macro get_eligibility_reason(hire_date_column, simulation_year_value, employment_status_column, already_enrolled_flag, scope_expression=none, first_eligible_date_column=none) %}
  CASE
    WHEN {{ employment_status_column }} != 'active' THEN 'not_active'
    WHEN COALESCE({{ already_enrolled_flag }}, false) = true THEN 'already_enrolled'
    WHEN NOT (
      {% if scope_expression is none %}
      {{ is_eligible_for_auto_enrollment(hire_date_column, simulation_year_value) }}
      {% else %}
      {{ is_eligible_for_auto_enrollment_scope(hire_date_column, simulation_year_value, scope_expression, first_eligible_date_column) }}
      {% endif %}
    ) THEN 'outside_scope'
    ELSE 'eligible'
  END
{% endmacro %}
