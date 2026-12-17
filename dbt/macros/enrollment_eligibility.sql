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

{% macro is_eligible_for_auto_enrollment_scope(hire_date_column, simulation_year_value, scope_expression) %}
  {% set cutoff = get_hire_date_cutoff() %}
  {% set start_year = var('start_year', 2025) | int %}

  CASE
    WHEN {{ scope_expression }} = 'new_hires_only' THEN
      CASE
        WHEN {{ simulation_year_value }} = {{ start_year }} THEN
          -- First year: eligible if hired on or after the cutoff date
          {{ hire_date_column }} IS NOT NULL
          AND CAST({{ hire_date_column }} AS DATE) >= CAST('{{ cutoff }}' AS DATE)
        ELSE
          -- Subsequent years: hired in the current simulation year and on or after cutoff
          {{ hire_date_column }} IS NOT NULL
          AND EXTRACT(YEAR FROM {{ hire_date_column }}) = {{ simulation_year_value }}
          AND CAST({{ hire_date_column }} AS DATE) >= CAST('{{ cutoff }}' AS DATE)
      END
    WHEN {{ scope_expression }} = 'all_eligible_employees' THEN
      -- All eligible: hired on or after cutoff date (inclusive)
      {{ hire_date_column }} IS NOT NULL
      AND CAST({{ hire_date_column }} AS DATE) >= CAST('{{ cutoff }}' AS DATE)
    ELSE false
  END
{% endmacro %}

{% macro get_eligibility_reason(hire_date_column, simulation_year_value, employment_status_column, already_enrolled_flag, scope_expression=none) %}
  CASE
    WHEN {{ employment_status_column }} != 'active' THEN 'not_active'
    WHEN COALESCE({{ already_enrolled_flag }}, false) = true THEN 'already_enrolled'
    WHEN NOT (
      {% if scope_expression is none %}
      {{ is_eligible_for_auto_enrollment(hire_date_column, simulation_year_value) }}
      {% else %}
      {{ is_eligible_for_auto_enrollment_scope(hire_date_column, simulation_year_value, scope_expression) }}
      {% endif %}
    ) THEN 'outside_scope'
    ELSE 'eligible'
  END
{% endmacro %}
