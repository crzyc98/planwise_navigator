{#
  Match-Magnet Ceiling Resolution (Feature 102)

  Returns a SQL expression for the per-employee deferral rate that the
  voluntary-enrollment "match magnet" snaps toward — i.e. the smallest
  deferral that captures the full employer match for that employee.

  The expression is keyed on `employer_match_status` so the magnet operates
  in ALL match modes (clarification: ceiling is derived from the applicable
  service/tenure/points tier, not a stale default):

    deferral_based     -> scalar ceiling from the active formula (passed in)
    graded_by_service  -> per-employee CASE over employer_match_graded_schedule
    points_based       -> per-employee CASE over points_match_tiers
    tenure_based        -> per-employee CASE over tenure_match_tiers (max_deferral_pct)
    tenure_graded      -> per-employee CASE: max(employee_max) within the band
    none / unknown, or employer_match_enabled: false -> 0 (magnet inactive)

  Arguments:
    - status: employer_match_status value (string literal)
    - years_of_service_col: SQL expr for integer years of service
    - points_col: SQL expr for points (age on December 31 + FLOOR(tenure))
    - deferral_scalar: numeric literal ceiling for deferral_based mode; with
      plan_design_parameters, used only for a design that has no tiers
    - plan_design_id_col: optional SQL expr for employee plan_design_id
    - hire_date_col: optional SQL expr for employee hire date; when
      employer_match.eligibility.hired_on_or_after is set, employees hired
      before the cutoff (or with NULL hire date) resolve to 0 (magnet inactive)

  All branches return DECIMAL(5,4). Tier percentages stored as whole numbers
  (e.g. 6 for 6%) are divided by 100; values <= 1 are treated as decimals.
#}

{% macro resolve_match_magnet_ceiling(status, years_of_service_col, points_col, deferral_scalar, plan_design_id_col=none, hire_date_col=none) %}
{%- if status == 'none' or not var('employer_match_enabled', true) -%}
CAST(0 AS DECIMAL(5,4))
{%- else -%}
{%- set employer_match_config = var('employer_match', {}) or {} -%}
{%- set match_eligibility = employer_match_config.get('eligibility') or {} -%}
{%- set match_hired_on_or_after = require_optional_iso_date(
  match_eligibility.get('hired_on_or_after', none),
  'employer_match.eligibility.hired_on_or_after'
) -%}
{%- if match_hired_on_or_after is not none and hire_date_col is not none -%}
CASE WHEN {{ hire_date_col }} IS NULL OR CAST({{ hire_date_col }} AS DATE) < CAST('{{ match_hired_on_or_after }}' AS DATE) THEN CAST(0 AS DECIMAL(5,4)) ELSE (
{%- endif -%}
{%- set plan_design_parameters_config = var('plan_design_parameters', none) -%}
{%- if plan_design_parameters_config and plan_design_id_col is not none -%}
CASE
{%- for design_id, parameters in plan_design_parameters_config | dictsort %}
  WHEN {{ plan_design_id_col }} = '{{ design_id | replace("'", "''") }}'
    THEN {{ plan_design_match_magnet_ceiling(
      parameters['match'], years_of_service_col, points_col, deferral_scalar
    ) }}
{%- endfor %}
  ELSE CAST(0 AS DECIMAL(5,4))
END
{%- else -%}
{%- set graded_schedule = var('employer_match_graded_schedule', []) -%}
{%- set points_tiers = var('points_match_tiers', []) -%}
{%- set tenure_tiers = var('tenure_match_tiers', []) -%}
{%- set tenure_graded_bands = var('tenure_graded_bands', []) -%}
{%- if status == 'deferral_based' -%}
CAST({{ deferral_scalar | float }} AS DECIMAL(5,4))
{%- elif status == 'graded_by_service' -%}
CAST(({{ get_tiered_match_max_deferral(years_of_service_col, graded_schedule, 0.06) }}) AS DECIMAL(5,4))
{%- elif status == 'points_based' -%}
CAST(({{ get_points_based_max_deferral(points_col, points_tiers, 0.06) }}) AS DECIMAL(5,4))
{%- elif status == 'tenure_based' -%}
  {%- if tenure_tiers | length > 0 -%}
CASE
  {%- for tier in tenure_tiers %}
  WHEN {{ years_of_service_col }} >= {{ tier.min_years | int }}
       {%- if tier.max_years is not none %} AND {{ years_of_service_col }} < {{ tier.max_years | int }}{% endif %}
  THEN CAST({{ (tier.max_deferral_pct | float / 100.0) if (tier.max_deferral_pct | float) > 1 else (tier.max_deferral_pct | float) }} AS DECIMAL(5,4))
  {%- endfor %}
  ELSE CAST(0.06 AS DECIMAL(5,4))
END
  {%- else -%}
CAST(0.06 AS DECIMAL(5,4))
  {%- endif -%}
{%- elif status == 'tenure_graded' -%}
{{ tenure_graded_match_ceiling(years_of_service_col, tenure_graded_bands) }}
{%- else -%}
CAST(0 AS DECIMAL(5,4))
{%- endif -%}
{%- endif -%}
{%- if match_hired_on_or_after is not none and hire_date_col is not none -%}
) END
{%- endif -%}
{%- endif -%}
{% endmacro %}

{% macro plan_design_match_magnet_ceiling(match_parameters, years_of_service_col, points_col, deferral_scalar) %}
{%- set family = match_parameters.get('family', 'deferral_based') -%}
{%- if family == 'deferral_based' -%}
  {#- The design's own tiers set the ceiling; the run-wide scalar applies only
      when it has none (#1432). -#}
  {%- set design_tiers = match_parameters.get('tiers') or [] -%}
  {%- set ns = namespace(ceiling=0.0 if design_tiers else (deferral_scalar | float)) -%}
  {%- for tier in design_tiers -%}
    {%- if tier['employee_max'] is not none and (tier['employee_max'] | float) > ns.ceiling -%}
      {%- set ns.ceiling = tier['employee_max'] | float -%}
    {%- endif -%}
  {%- endfor -%}
CAST({{ ns.ceiling | float }} AS DECIMAL(5,4))
{%- elif family == 'graded_by_service' -%}
CASE
  {%- for band in match_parameters.get('graded_schedule', []) %}
  WHEN {{ years_of_service_col }} >= {{ band['min_value'] | int }}
    {%- if band['max_value'] is not none %} AND {{ years_of_service_col }} < {{ band['max_value'] | int }}{% endif %}
    THEN CAST({{ band['max_deferral_pct'] | float }} AS DECIMAL(5,4))
  {%- endfor %}
  ELSE CAST(0 AS DECIMAL(5,4))
END
{%- elif family == 'points_based' -%}
CASE
  {%- for band in match_parameters.get('points_tiers', []) %}
  WHEN {{ points_col }} >= {{ band['min_value'] | int }}
    {%- if band['max_value'] is not none %} AND {{ points_col }} < {{ band['max_value'] | int }}{% endif %}
    THEN CAST({{ band['max_deferral_pct'] | float }} AS DECIMAL(5,4))
  {%- endfor %}
  ELSE CAST(0 AS DECIMAL(5,4))
END
{%- elif family == 'tenure_graded' -%}
{{ tenure_graded_match_ceiling(years_of_service_col, match_parameters.get('tenure_graded_bands', [])) }}
{%- elif family == 'none' -%}
CAST(0 AS DECIMAL(5,4))
{%- else -%}
CAST(0 AS DECIMAL(5,4))
{%- endif -%}
{% endmacro %}

{#
  Highest matched deferral rate (max employee_max) in the tenure-graded band that
  covers the employee, or 0 outside every band. Shared by the match magnet and the
  match-response events so both target the same rate (#1432).
#}
{% macro tenure_graded_match_ceiling(years_of_service_col, bands) %}
{%- if bands -%}
CASE
  {%- for band in bands %}
    {%- set ns = namespace(ceiling=0.0) -%}
    {%- for tier in band['tiers'] -%}
      {%- if tier['employee_max'] is not none and (tier['employee_max'] | float) > ns.ceiling -%}
        {%- set ns.ceiling = tier['employee_max'] | float -%}
      {%- endif -%}
    {%- endfor %}
  WHEN {{ years_of_service_col }} >= {{ band['min_years'] | int }}
    {%- if band['max_years'] is not none %} AND {{ years_of_service_col }} < {{ band['max_years'] | int }}{% endif %}
    THEN CAST({{ ns.ceiling | float }} AS DECIMAL(5,4))
  {%- endfor %}
  ELSE CAST(0 AS DECIMAL(5,4))
END
{%- else -%}
CAST(0 AS DECIMAL(5,4))
{%- endif -%}
{% endmacro %}
