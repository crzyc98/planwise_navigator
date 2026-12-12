{% macro match_family_arm_none() %}
SELECT
  ec.employee_id, ec.plan_design_id, ec.simulation_year,
  ec.eligible_compensation, ec.deferral_rate, ec.annual_deferrals,
  ec.years_of_service, lim.irs_401a17_limit,
  0.0::DECIMAL(18,2) AS match_amount,
  'none'::VARCHAR AS formula_type,
  'none'::VARCHAR AS formula_family,
  NULL::INT AS applied_points,
  1::INTEGER AS resolution_count
FROM employee_contributions ec
CROSS JOIN irs_compensation_limits lim
INNER JOIN plan_design_parameters pdp
  ON pdp.plan_design_id = ec.plan_design_id
 AND pdp.match_formula_family = 'none'
{% endmacro %}
