{#- Numeric dbt vars placed straight into SQL pass through this macro, as
    require_number(var('name', default), 'name'). It returns the value
    unchanged, so compiled SQL is the same, and stops the compile when the
    value is not a number (booleans included). The Python side checks the
    same vars first (dbt_var_validation.py). -#}
{%- macro require_number(value, name, allow_none=false) -%}
  {%- if value is none and allow_none -%}
    {{- return(value) -}}
  {%- endif -%}
  {%- if value is not number or value is boolean -%}
    {{- exceptions.raise_compiler_error("dbt var " ~ name ~ " must be a number") -}}
  {%- endif -%}
  {{- return(value) -}}
{%- endmacro -%}
