{#- Numeric dbt vars placed straight into SQL pass through this macro, as
    require_number(var('name', default), 'name'). It returns the value
    unchanged, so compiled SQL is the same, and stops the compile when the
    value is not a finite number (booleans included). dbt reads --vars as
    YAML 1.1, which keeps a number such as 1e-05 as text, so that exact form
    is read as a float for the check and still returned unchanged. The Python
    side checks the same vars first (dbt_var_validation.py). -#}
{%- macro require_number(value, name, allow_none=false) -%}
  {%- if value is none and allow_none -%}
    {{- return(value) -}}
  {%- endif -%}
  {%- set exponent_text = value is string and modules.re.fullmatch('-?[0-9]+([.][0-9]*)?[eE][-+]?[0-9]+', value) -%}
  {%- set checked = value | float if exponent_text else value -%}
  {%- if checked is not number or checked is boolean or checked != checked or (checked - checked) != 0 -%}
    {{- exceptions.raise_compiler_error("dbt var " ~ name ~ " must be a finite number") -}}
  {%- endif -%}
  {{- return(value) -}}
{%- endmacro -%}
