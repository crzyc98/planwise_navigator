{#-
  Return the on-run-start statement that points DuckDB's spill files at the
  `temp_directory` var, or nothing when the var is unset or blank. With nothing set,
  DuckDB keeps spill files in `<database file>.tmp` beside the database and
  removes that directory when the connection closes.
-#}
{% macro duckdb_temp_directory() %}
  {%- set directory = var('temp_directory', none) -%}
  {%- if directory is not none and directory | string | trim -%}
    PRAGMA temp_directory='{{ directory | string | replace("'", "''") }}'
  {%- endif -%}
{% endmacro %}
