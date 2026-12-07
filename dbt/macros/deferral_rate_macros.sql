/*
Epic E049: Census Deferral Rate Integration - Macros
Provides standardized deferral rate configuration functions
*/

{% macro default_deferral_rate() %}
    {{ require_number(var('auto_enrollment_default_deferral_rate', 0.02), 'auto_enrollment_default_deferral_rate') }}
{% endmacro %}

{% macro plan_deferral_cap() %}
    {{ var('plan_deferral_cap', 0.75) }}
{% endmacro %}

{% macro census_fallback_rate() %}
    {{ var('census_fallback_rate', 0.03) }}
{% endmacro %}
