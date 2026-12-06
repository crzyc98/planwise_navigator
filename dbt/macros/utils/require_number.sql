{#- Numeric dbt vars placed straight into SQL pass through this macro, as
    require_number(var('name', default), 'name'). It returns the value
    unchanged, so compiled SQL is the same, and stops the compile when the
    value is not a finite number (booleans included). dbt reads --vars as
    YAML 1.1, which keeps a number such as 1e-05 as text, so that exact form
    is returned unchanged too. The Python side checks the same vars first
    (dbt_var_validation.py). -#}
{%- macro require_number(value, name, allow_none=false) -%}
  {%- if value is none and allow_none -%}
    {{- return(value) -}}
  {%- endif -%}
  {%- if value is string and modules.re.fullmatch('-?[0-9]+([.][0-9]*)?[eE][-+]?[0-9]+', value) -%}
    {{- return(value) -}}
  {%- endif -%}
  {%- if value is not number or value is boolean or value != value or (value - value) != 0 -%}
    {{- exceptions.raise_compiler_error("dbt var " ~ name ~ " must be a finite number") -}}
  {%- endif -%}
  {{- return(value) -}}
{%- endmacro -%}
