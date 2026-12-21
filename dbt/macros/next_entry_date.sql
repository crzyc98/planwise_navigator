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


{# Compute the calendar date on which an employee reaches `threshold` hours
   starting from `hire_date_expr`, earning at annual rate `full_year_hours_expr`
   (hours per calendar year, scaled by each calendar year's exact length 365/366).
   Accumulates the hire calendar year, full subsequent calendar years, and the
   final partial calendar year separately so leap years never push an exact
   multi-year completion into the following year (H11). #}
{% macro hours_qualification_date(hire_date_expr, full_year_hours_expr, threshold) %}
(
  CASE
    WHEN ({{ hire_date_expr }}) IS NULL OR ({{ full_year_hours_expr }}) <= 0 THEN NULL::DATE
    WHEN {{ threshold }} <= (
      ({{ full_year_hours_expr }})
      * (DATEDIFF('day', CAST({{ hire_date_expr }} AS DATE), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31)) + 1)::DOUBLE
      / DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
    ) + 1e-9 THEN
      LEAST(
        MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31),
        CAST(
          CAST({{ hire_date_expr }} AS DATE)
          + INTERVAL (
              GREATEST(
                1,
                CAST(
                  CEIL(
                    ({{ threshold }} / ({{ full_year_hours_expr }})::DOUBLE)
                    * DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
                    - 1e-9
                  ) AS INTEGER
                )
              ) - 1
            ) DAY
          AS DATE
        )
      )
    WHEN CAST(
      FLOOR(
        (
          {{ threshold }} - (
            ({{ full_year_hours_expr }})
            * (DATEDIFF('day', CAST({{ hire_date_expr }} AS DATE), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31)) + 1)::DOUBLE
            / DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
          ) - 1e-9
        ) / ({{ full_year_hours_expr }})::DOUBLE
      ) AS BIGINT
    ) > 100 THEN NULL::DATE
    ELSE
      LEAST(
        MAKE_DATE(
          YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1 + CAST(
            FLOOR(
              (
                {{ threshold }} - (
                  ({{ full_year_hours_expr }})
                  * (DATEDIFF('day', CAST({{ hire_date_expr }} AS DATE), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31)) + 1)::DOUBLE
                  / DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
                ) - 1e-9
              ) / ({{ full_year_hours_expr }})::DOUBLE
            ) AS INTEGER
          ),
          12,
          31
        ),
        CAST(
          MAKE_DATE(
            YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1 + CAST(
              FLOOR(
                (
                  {{ threshold }} - (
                    ({{ full_year_hours_expr }})
                    * (DATEDIFF('day', CAST({{ hire_date_expr }} AS DATE), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31)) + 1)::DOUBLE
                    / DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
                  ) - 1e-9
                ) / ({{ full_year_hours_expr }})::DOUBLE
              ) AS INTEGER
            ),
            1,
            1
          )
          + INTERVAL (
              GREATEST(
                1,
                CAST(
                  CEIL(
                    (
                      (
                        {{ threshold }} - (
                          ({{ full_year_hours_expr }})
                          * (DATEDIFF('day', CAST({{ hire_date_expr }} AS DATE), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31)) + 1)::DOUBLE
                          / DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
                        )
                        - CAST(
                            FLOOR(
                              (
                                {{ threshold }} - (
                                  ({{ full_year_hours_expr }})
                                  * (DATEDIFF('day', CAST({{ hire_date_expr }} AS DATE), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31)) + 1)::DOUBLE
                                  / DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
                                ) - 1e-9
                              ) / ({{ full_year_hours_expr }})::DOUBLE
                            ) AS INTEGER
                          ) * ({{ full_year_hours_expr }})::DOUBLE
                      ) / ({{ full_year_hours_expr }})::DOUBLE
                    )
                    * DATEDIFF(
                        'day',
                        MAKE_DATE(
                          YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1 + CAST(
                            FLOOR(
                              (
                                {{ threshold }} - (
                                  ({{ full_year_hours_expr }})
                                  * (DATEDIFF('day', CAST({{ hire_date_expr }} AS DATE), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31)) + 1)::DOUBLE
                                  / DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
                                ) - 1e-9
                              ) / ({{ full_year_hours_expr }})::DOUBLE
                            ) AS INTEGER
                          ),
                          1,
                          1
                        ),
                        MAKE_DATE(
                          YEAR(CAST({{ hire_date_expr }} AS DATE)) + 2 + CAST(
                            FLOOR(
                              (
                                {{ threshold }} - (
                                  ({{ full_year_hours_expr }})
                                  * (DATEDIFF('day', CAST({{ hire_date_expr }} AS DATE), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 12, 31)) + 1)::DOUBLE
                                  / DATEDIFF('day', MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)), 1, 1), MAKE_DATE(YEAR(CAST({{ hire_date_expr }} AS DATE)) + 1, 1, 1))::DOUBLE
                                ) - 1e-9
                              ) / ({{ full_year_hours_expr }})::DOUBLE
                            ) AS INTEGER
                          ),
                          1,
                          1
                        )
                      )::DOUBLE
                    - 1e-9
                  ) AS INTEGER
                )
              ) - 1
            ) DAY
          AS DATE
        )
      )
  END
)
{% endmacro %}
