{{
  config(
    severity='error',
    tags=['data_quality', 'e058', 'match_eligibility']
  )
}}

/*
  Data Quality Test: E058 Match Eligibility Reason Consistency

  Validates that match_eligibility_reason is consistent with eligible_for_match flag:
  - With a design/run-wide exclusion (#1430) or hire-date cutoff (#1425),
    'design_excluded', 'hired_before_cutoff', and 'missing_hire_date'
    mean eligible_for_match=false, in both modes
  - Otherwise, in backward compatibility mode the reason is 'backward_compatibility_simple_rule'
  - In configured mode, 'eligible' means eligible_for_match=true
  - Other reasons (insufficient_hours, insufficient_tenure, inactive_eoy) mean eligible_for_match=false

  Returns rows where eligibility reason is inconsistent with the eligible_for_match flag.
*/

SELECT
  employee_id,
  simulation_year,
  match_eligibility_reason,
  eligible_for_match,
  match_apply_eligibility,
  'inconsistent_reason_and_flag' AS violation_type
FROM {{ ref('int_employer_eligibility') }}
WHERE NOT (
  -- In backward compatibility mode, reason is 'backward_compatibility_simple_rule'
  -- unless excluded by design/run-wide none (#1430) or hire-date cutoff (#1425).
  (match_apply_eligibility = false AND match_eligibility_reason = 'backward_compatibility_simple_rule') OR
  -- In configured mode, 'eligible' means eligible_for_match=true
  (match_apply_eligibility = true AND match_eligibility_reason = 'eligible' AND eligible_for_match = true) OR
  -- Design/run-wide exclusion (#1430), hire-date exclusion (#1425), and entry-gate
  -- exclusions apply in both modes and always mean eligible_for_match=false
  (match_eligibility_reason IN ('design_excluded', 'hired_before_cutoff', 'missing_hire_date', 'entry_hours_unmet', 'insufficient_age', 'before_entry_date') AND eligible_for_match = false) OR
  -- Other configured-mode exclusions mean eligible_for_match=false
  (match_apply_eligibility = true AND match_eligibility_reason IN ('insufficient_hours', 'insufficient_tenure', 'inactive_eoy') AND eligible_for_match = false)
)
