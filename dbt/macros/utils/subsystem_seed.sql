{%- macro subsystem_seed(subsystem) -%}
{%- set seed = var('random_seed_' ~ subsystem, var('random_seed', 42)) -%}
{%- if seed is not integer -%}{{ exceptions.raise_compiler_error('dbt var random_seed_' ~ subsystem ~ ' must be an integer') }}{%- endif -%}
{{ seed }}
{%- endmacro -%}
