{# Compute the plan entry date coincident with or next following qual_date.
   Supported frequencies: 'immediate', 'monthly', 'quarterly', 'semi_annual', 'annual'.
   frequency_expr may be a SQL string literal (e.g. "'annual'") or a VARCHAR column. #}
{% macro next_entry_date(qual_date, frequency_expr="'immediate'") %}
CASE
  WHEN ({{ qual_date }}) IS NULL THEN NULL::DATE
  WHEN {{ frequency_expr }} = 'monthly' THEN
    CASE
      WHEN EXTRACT(DAY FROM CAST({{ qual_date }} AS DATE)) = 1
        THEN CAST({{ qual_date }} AS DATE)
      ELSE CAST(DATE_TRUNC('month', CAST({{ qual_date }} AS DATE)) + INTERVAL 1 MONTH AS DATE)
    END
  WHEN {{ frequency_expr }} = 'quarterly' THEN
    CASE
      WHEN CAST(DATE_TRUNC('quarter', CAST({{ qual_date }} AS DATE)) AS DATE) = CAST({{ qual_date }} AS DATE)
        THEN CAST({{ qual_date }} AS DATE)
      ELSE CAST(DATE_TRUNC('quarter', CAST({{ qual_date }} AS DATE)) + INTERVAL 3 MONTH AS DATE)
    END
  WHEN {{ frequency_expr }} = 'semi_annual' THEN
    CASE
      WHEN EXTRACT(MONTH FROM CAST({{ qual_date }} AS DATE)) = 1
       AND EXTRACT(DAY FROM CAST({{ qual_date }} AS DATE)) = 1
        THEN CAST({{ qual_date }} AS DATE)
      WHEN CAST({{ qual_date }} AS DATE) <= MAKE_DATE(EXTRACT(YEAR FROM CAST({{ qual_date }} AS DATE))::INTEGER, 7, 1)
        THEN MAKE_DATE(EXTRACT(YEAR FROM CAST({{ qual_date }} AS DATE))::INTEGER, 7, 1)
      ELSE MAKE_DATE(EXTRACT(YEAR FROM CAST({{ qual_date }} AS DATE))::INTEGER + 1, 1, 1)
    END
  WHEN {{ frequency_expr }} = 'annual' THEN
    CASE
      WHEN EXTRACT(MONTH FROM CAST({{ qual_date }} AS DATE)) = 1
       AND EXTRACT(DAY FROM CAST({{ qual_date }} AS DATE)) = 1
        THEN CAST({{ qual_date }} AS DATE)
      ELSE MAKE_DATE(EXTRACT(YEAR FROM CAST({{ qual_date }} AS DATE))::INTEGER + 1, 1, 1)
    END
  ELSE CAST({{ qual_date }} AS DATE)
END
{% endmacro %}
