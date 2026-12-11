{#- Validate an optional ISO calendar date (YYYY-MM-DD) dbt var before placing
    it into SQL. Returns the trimmed ISO string when set, or none when unset or
    blank, and stops compilation on any malformed value without echoing the
    rejected input. Mirrors parse_optional_iso_date() in
    planalign_orchestrator/config/workforce.py. -#}
{%- macro require_optional_iso_date(value, name) -%}
  {%- if value is none -%}
    {{- return(none) -}}
  {%- elif value is boolean or value is number -%}
    {{- exceptions.raise_compiler_error(name ~ " must be an ISO date (YYYY-MM-DD)") -}}
  {%- else -%}
    {%- set text = value | string | trim -%}
    {%- if text == '' -%}
      {{- return(none) -}}
    {%- else -%}
      {%- if not modules.re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}', text) -%}
        {{- exceptions.raise_compiler_error(name ~ " must be an ISO date (YYYY-MM-DD)") -}}
      {%- endif -%}
      {%- set year = text[0:4] | int -%}
      {%- set month = text[5:7] | int -%}
      {%- set day = text[8:10] | int -%}
      {%- set is_leap = (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) -%}
      {%- set max_days = [0, 31, 29 if is_leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31] -%}
      {%- if year < 1 or month < 1 or month > 12 or day < 1 or day > max_days[month] -%}
        {{- exceptions.raise_compiler_error(name ~ " must be an ISO date (YYYY-MM-DD)") -}}
      {%- endif -%}
      {{- return(text) -}}
    {%- endif -%}
  {%- endif -%}
{%- endmacro -%}
