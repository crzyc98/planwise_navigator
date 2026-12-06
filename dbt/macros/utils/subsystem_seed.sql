{%- macro subsystem_seed(subsystem) -%}{{ require_number(var('random_seed_' ~ subsystem, var('random_seed', 42)), 'random_seed_' ~ subsystem, integer=true) }}{%- endmacro -%}
