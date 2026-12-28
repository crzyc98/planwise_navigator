# Plan-design assignment

`plan_design_assignment` assigns every employee exactly one design without
changing any plan formula. Rules are evaluated in list order only when the
employee first enters the simulation; the resulting assignment is then carried
forward by `int_plan_design_assignment_accumulator`.

```yaml
plan_design_id: legacy_design  # retained for backward compatibility
plan_design_assignment:
  default_plan_design_id: legacy_design
  rules:
    - type: hire_date_cutoff
      cutoff: 2026-01-01
      plan_design_id: current_design
```

Employees hired on or after the cutoff receive `current_design`; all others
receive `legacy_design`. When multiple rules are configured, they are evaluated
as a first-match `CASE` on `hire_date >= cutoff` and must be listed in strictly
descending cutoff order (newest cutoff first). Out-of-order rules are rejected
when a run starts (such configs were accepted before). Studio still opens a
saved scenario that has them so the rules can be corrected, but until they are,
its configuration preview is unavailable and settings filled from engine values
show as unresolved because an earlier cutoff
listed first would silently disable later rules; duplicate cutoff dates are also
rejected. Existing employees are never reevaluated in later
years. If the block is omitted, the legacy scalar `plan_design_id` is used and
the generated results retain the prior single-design behavior.

The config fingerprint covers the complete ordered assignment block. The
append-only `run_metadata.design_set_json` column also records the sorted set of
design IDs that the run can assign.

## Setting it up in Studio

On the DC Plan page, turn on **Grandfathered plan design (advanced)**. It is
off by default and adds nothing to the saved configuration until you use it.

- **Hire-date cutoff.** Employees hired on or after this date get the new-hire
  design. Everyone hired earlier keeps the plan set on the page.
- **Design names.** The plan design IDs shown in results (defaults
  `existing_employees` and `new_hires`).
- **What is different for new hires.** The employer match, the core
  contribution, or both. Each uses the same editor as the plan-wide formula and
  can choose **No match** (`match.family: none`) or **No core contribution**
  (`employer_core.family: none`); existing employees can also drop match or core
  while keeping the contribution enabled on the page for new hires.
  Eligibility rules, automatic enrollment, automatic increases and employee
  behavior stay the same for both designs.
- **Who gets which design** previews every hire-date cohort and its formulas
  before a run, including any core or match hire-date limits set on the page,
  showing **No match** / **No core contribution** for `none` designs and noting
  when a run-wide `none` status turns a contribution off for everyone.
  Problems that would stop a run (a missing or invalid cutoff or name,
  identical designs, empty or overlapping tiers, match rates above 100%, a
  missing integration level) block saving with a message. If a loaded scenario
  has out-of-order `plan_design_assignment.rules`, Studio shows an inline
  warning in the panel explaining that the run will fail until the rules are
  reordered newest cutoff first (without blocking opening or saving).

Studio saves `plan_design_assignment` with one `hire_date_cutoff` rule and two
complete `plan_design_parameters` entries. Turning the panel off asks first if
the setup was saved; saving then writes `null` for both keys, so everyone uses
the plan on the page, including when the setup came from the workspace. A setup
Studio didn't write in this shape (more than one cutoff, designs differing in
more than match and core, or an existing-employee design that differs from the
page) loads read-only and is kept exactly as saved. A scenario adds to its
workspace's designs rather than replacing them, so when the workspace already
defines designs, a scenario must use the same design names.

This is not Cost Comparison's **Grandfather existing employees** option, which
combines results from two separately completed runs. Here both designs run
inside one simulation.

## Per-design benefits

Assignment and benefit terms are separate. `plan_design_parameters` maps design
IDs to complete parameter sets for match, employer core, auto-enrollment,
deferral escalation, and eligibility. When enabling this map, supply definitions
for every assignable design; an assignment rule by itself does not change a
formula. The typed fields and units are defined in
[`plan_design.py`](../planalign_orchestrator/config/plan_design.py).

Supported match families are `deferral_based`, `graded_by_service`,
`tenure_graded`, `points_based`, and `none`. Core families are `flat`,
`graded_by_service`, `age_banded`, `points_based`, and `none`. Match rates and
flat/service core rates are fractions; age/points core schedule rates are
percentages. Bands use lower inclusive, upper exclusive bounds. Per-design
auto-enrollment controls the default deferral, window, and scope; eligibility
controls waiting days; escalation controls increment and cap. Other global rules
still apply.

### Dropping core or match (`none`) and run-wide precedence

A plan design can omit the employer match (`match.family: none`), the employer
core contribution (`employer_core.family: none`), or both. When `family: none`
is set, `cap_percent` / `contribution_rate` and schedules may be omitted and
default to `0.0` (and core integration is off for that design).

- **Precedence:** a run-wide `none` wins. With a run-wide core status of `none`
  every design gets no core contribution, and with a run-wide match status of
  `none` every design gets no match. The run-wide status is `dc_plan.core_status`
  / `dc_plan.match_status` when set; only when `dc_plan` leaves it unset does
  `employer_core_contribution.status` / `employer_match.employer_match_status`
  apply. Otherwise any design with `family: none` gets no contribution and all
  other designs are unaffected.
- **A design never inherits `none`.** A design that leaves out its family takes
  the engine-section formula (`employer_match.employer_match_status` /
  `employer_core_contribution.status`), not the `dc_plan` status, except that
  an engine-section `none` falls back to deferral-based match / flat core. Such a design must still carry its own tiers
  or rate, or say `family: none` itself.
- **Eligibility and audit trail:** employees excluded by a run-wide `none` or by
  their assigned design are recorded as not eligible
  (`eligible_for_core = FALSE` / `eligible_for_match = FALSE` in
  `int_employer_eligibility` and `fct_workforce_snapshot`) with reason
  `design_excluded` in `core_eligibility_reason` / `match_eligibility_reason`,
  and `$0` contribution — never as eligible at 0%.
- **No match means no match magnet or match response:** employees in a
  `match.family: none` design (or in any run with a run-wide
  `match_status: none` or `dc_plan.match_enabled: false`) have a voluntary
  match-magnet ceiling of `0` (magnet inactive in both directions) and generate
  no `deferral_match_response` events (neither upward nor downward).
  They keep deferring and keep any employer core contribution they qualify for.
- **Each design has its own match ceiling:** the match magnet and match response
  target the top of the match tiers in the employee's own design (for a banded
  match, in the employee's band), even when the run-wide match goes higher.
- **The older off switches keep the eligibility flags.** `dc_plan.core_enabled: false`,
  `employer_core_contribution.enabled: false` and `dc_plan.match_enabled: false`
  pay nothing to every design without changing the eligibility flags and reasons.

Employee-level `fct_yearly_events` and `fct_workforce_snapshot` facts expose the
assigned design ID. Review contributions and participation by this ID when
comparing grandfathered cohorts: scenario totals combine their outcomes.
These configurations estimate benefits under supplied terms; they do not
validate the terms against a plan document or determine legal compliance.

## Employer core and match hire-date eligibility

To limit the employer non-elective core contribution or the employer match to
employees hired on or after a date without creating extra designs, set **Only
for employees hired on or after** under **Employer core contribution** or
**Employer match** eligibility on Studio's DC Plan page (or set
`employer_core_contribution.eligibility.hired_on_or_after` /
`dc_plan.core_hired_on_or_after` and
`employer_match.eligibility.hired_on_or_after` /
`dc_plan.match_hired_on_or_after` in YAML). The two dates are independent: a
plan can limit core, match, both with different dates, or neither. Leave the
input blank for everyone; Studio shows active dates in the collapsed panel
summaries, warns inline when a date is after the last simulated year, and keeps
the Grandfathered plan design panel editable with every hire-date cohort shown
in its preview. Setting only the match date does not change a legacy match
configuration's eligibility mode (`employer_match.apply_eligibility: false`).

```yaml
employer_core_contribution:
  eligibility:
    hired_on_or_after: 2013-01-01  # optional; omit or set null for all employees

employer_match:
  eligibility:
    hired_on_or_after: 2013-01-01  # optional; omit or set null for all employees
```

- **Inclusive comparison:** employees satisfy a cutoff when
  `employee_hire_date >= hired_on_or_after`. "Hired after 2012" is entered as
  `2013-01-01`.
- **Plan-wide and additive:** each cutoff applies across every assigned plan
  design and every formula family on top of the tenure, hours, and year-end
  rules. New-hire and termination exceptions (`allow_new_hires`,
  `allow_terminated_new_hires`, `allow_experienced_terminations`) do not bypass
  it, and the match cutoff still applies when
  `employer_match.apply_eligibility` is `false`. Year-of-hire proration and the
  IRS 401(a)(17) compensation cap are unchanged.
- **No match means no match response:** employees excluded from the employer
  match by `employer_match.eligibility.hired_on_or_after` have a voluntary
  match-magnet ceiling of `0` (magnet inactive in both directions) and generate
  no `deferral_match_response` events. Their enrollment and deferral rates
  otherwise follow the same assumptions as everyone else. Year-by-year tenure,
  hours, and year-end match eligibility tests do not change deferral behavior.
- **Composes with grandfathering:** combining a hire-date cutoff with a
  two-design `plan_design_assignment` produces three cohorts (hired before the
  cutoff: no core or match; hired from the cutoff to the design rule: default
  design's benefit; hired on or after the design rule: new-hire design's
  benefit).
- **Audit columns and reason precedence:** `int_employer_eligibility` records
  `core_eligibility_reason` and `match_eligibility_reason` plus
  `core_hired_on_or_after` and `match_hired_on_or_after`, and
  `fct_workforce_snapshot` exposes `eligible_for_core` and `eligible_for_match`.
  When multiple exclusions apply to the same employee in a year, reasons are
  evaluated in this fixed order (in both match eligibility modes):
  1. `design_excluded` (the run-wide status is `none` or the employee's assigned
     plan design has `family: none`)
  2. `missing_hire_date` (hire-date cutoff is set and `employee_hire_date` is
     missing)
  3. `hired_before_cutoff` (hire-date cutoff is set and `employee_hire_date` is
     earlier than `hired_on_or_after`)
  4. Annual eligibility rules (`backward_compatibility_simple_rule` when
     `employer_match.apply_eligibility` is `false`, or `insufficient_hours`,
     `insufficient_tenure`, `inactive_eoy`, and finally `eligible`). An employee
     with no hire date who is not eligible and fits none of these is recorded as
     `missing_hire_date`, even without a cutoff.
- **Edge cases and warnings:** a census with missing hire dates stops at staging
  by default. With `setup.enforce_contracts: false`, a missing hire date fails
  closed (`eligible_for_core = FALSE` / `eligible_for_match = FALSE`, reason
  `missing_hire_date`) and logs a run warning. A cutoff after the last simulated
  year is allowed and logs a run warning that nobody will receive that benefit.
  Acquired groups keep their acquisition date as `employee_hire_date`
  (prior-service credit does not change the hire-date test), and rehires are not
  modelled — the census `employee_hire_date` governs. An explicit `null` or
  blank string in `dc_plan.core_hired_on_or_after` or
  `dc_plan.match_hired_on_or_after` clears a workspace-inherited cutoff. Within
  a single layer, the `dc_plan` key wins. When Studio merges a scenario over its
  workspace, the scenario's value (including an explicit clear) wins even if the
  two layers use different keys. `planalign batch` merges key by key, so there a
  `dc_plan` value in the base config still wins over an engine-key value in the
  scenario: use the same key in both. Studio always writes the
  date under the `dc_plan` key only.
