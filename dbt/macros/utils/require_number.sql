{#- Numeric dbt vars placed straight into SQL pass through these macros. They
    return the value unchanged, so compiled SQL is the same, and stop the
    compile when the value is not a number (booleans included). The Python
    side checks the same vars first (dbt_var_validation.py). -#}
{%- macro require_number(value, name, integer=false, allow_none=false) -%}
  {%- if value is none and allow_none -%}
    {{- return(value) -}}
  {%- endif -%}
  {%- if integer -%}
    {%- set ok = value is integer -%}
  {%- else -%}
    {%- set ok = value is number and value is not boolean -%}
  {%- endif -%}
  {%- if not ok -%}
    {{- exceptions.raise_compiler_error("dbt var " ~ name ~ " must be " ~ ("an integer" if integer else "a number")) -}}
  {%- endif -%}
  {{- return(value) -}}
{%- endmacro -%}

{%- macro number_var(name, default, allow_none=false) -%}
  {{- return(require_number(var(name, default), name, allow_none=allow_none)) -}}
{%- endmacro -%}
