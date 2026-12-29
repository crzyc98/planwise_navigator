{# Age reached by December 31 of `year`, for employer formulas and age-based limits.

   `current_age` can't be used there: for census employees it is their age at the
   end of the previous year, but for hires it is already the age reached in the
   year (#1485). It is only the fallback when the birth date is missing. #}
{% macro age_at_year_end(birth_date, current_age, year) -%}
COALESCE({{ year }} - YEAR({{ birth_date }}), {{ current_age }})
{%- endmacro %}
