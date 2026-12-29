/**
 * E056: Read-only Plan Design Modal
 *
 * Displays the full DC plan configuration in a read-only modal,
 * accessible from the analysis page's "View Plan Design" button.
 * Reads directly from the raw anchorConfig API response.
 */

import React, { useEffect, useCallback } from 'react';
import { X, ShieldCheck, Zap, Settings, TrendingUp, Clock, CheckCircle, XCircle, Users } from 'lucide-react';
import { describeAssignedDesigns } from './planDesignDescriptions';
import { contributionOff, displayedHiredOnOrAfter } from './planDesignLimits';

interface PlanDesignModalProps {
  readonly config: Record<string, any> | null;
  readonly onClose: () => void;
}

// Read-only display field
const Field = ({ label, value, suffix }: Readonly<{ label: string; value: React.ReactNode; suffix?: string }>) => (
  <div className="sm:col-span-3">
    <dt className="text-xs font-medium text-ink-muted">{label}</dt>
    <dd className="mt-0.5 text-sm text-ink">
      {value}{suffix ? <span className="text-ink-muted ml-0.5">{suffix}</span> : null}
    </dd>
  </div>
);

const StatusBadge = ({ enabled }: Readonly<{ enabled: boolean }>) => (
  <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium ${enabled ? 'bg-success-surface text-success-ink' : 'bg-surface-subtle text-ink-muted'}`}>
    {enabled ? <CheckCircle size={12} /> : <XCircle size={12} />}
    {enabled ? 'Enabled' : 'Disabled'}
  </span>
);

const SectionHeader = ({ icon: Icon, title, children }: Readonly<{ icon: React.ElementType; title: string; children?: React.ReactNode }>) => (
  <div className="flex items-center justify-between border-b border-border pb-2 mb-4">
    <div className="flex items-center gap-2">
      <Icon size={16} className="text-ink-muted" />
      <h3 className="text-sm font-semibold text-ink">{title}</h3>
    </div>
    {children}
  </div>
);

// Convert decimal (0-1) to display percentage, handling values that might already be in percent
function toPercent(val: number | null | undefined, alreadyPercent = false): string {
  if (val == null) return '--';
  if (alreadyPercent) return `${val}`;
  return `${(val * 100).toFixed(1)}`;
}

export function formatIntegrationLevel(dc: Record<string, any>): string {
  switch (dc.core_integration_level_mode) {
    case 'percent_of_ss_wage_base':
      return `${dc.core_integration_level_value ?? '--'}% of the Social Security wage base`;
    case 'fixed_dollar':
      return dc.core_integration_level_value != null
        ? `$${Number(dc.core_integration_level_value).toLocaleString()}`
        : '--';
    default:
      return 'Social Security wage base';
  }
}

export function formatMatchMode(mode: string | undefined): string {
  switch (mode) {
    case 'deferral_based': return 'Deferral-Based';
    case 'graded_by_service': return 'Graded by Service';
    case 'tenure_based': return 'Tenure-Based';
    case 'tenure_graded': return 'Tenure-Graded';
    case 'points_based': return 'Points-Based';
    case 'age_banded': return 'Age-Banded';
    case 'none': return 'No match';
    default: return mode || '--';
  }
}

export function formatCoreType(status: string | undefined): string {
  switch (status) {
    case 'flat': return 'Flat Rate';
    case 'graded_by_service': return 'Graded by Service';
    case 'points_based': return 'Points-Based';
    case 'age_banded': return 'Age-Banded';
    case 'none': return 'No core contribution';
    default: return status || '--';
  }
}

function formatScope(scope: string | undefined): string {
  switch (scope) {
    case 'new_hires_only': return 'New Hires Only';
    case 'all_eligible': return 'All Eligible Employees';
    default: return scope || '--';
  }
}

export function PlanDesignModal({ config, onClose }: PlanDesignModalProps) {
  const dc = config?.dc_plan || {};

  const handleKeyDown = useCallback((e: KeyboardEvent) => {
    if (e.key === 'Escape') onClose();
  }, [onClose]);

  useEffect(() => {
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [handleKeyDown]);

  // Derive match tiers for display
  const matchMode = dc.match_status || 'deferral_based';
  const matchTiers: any[] = dc.match_tiers || [];
  const tenureMatchTiers: any[] = dc.tenure_match_tiers || [];
  const pointsMatchTiers: any[] = dc.points_match_tiers || [];

  // Derive core schedule for display
  const coreStatus = dc.core_status || 'flat';
  const coreGradedSchedule: any[] = dc.core_graded_schedule || [];
  const corePointsSchedule: any[] = dc.core_points_schedule || [];
  const coreAgeSchedule: any[] = dc.core_age_schedule || [];

  const matchOff = contributionOff(config ?? {}, 'match');
  const matchOn = Boolean(dc.match_enabled) && !matchOff;
  const coreOn = Boolean(dc.core_enabled) && !contributionOff(config ?? {}, 'core');
  const matchHiredOnOrAfter = displayedHiredOnOrAfter(config, 'match');
  const coreHiredOnOrAfter = displayedHiredOnOrAfter(config, 'core');
  const assignedDesigns = describeAssignedDesigns(config);

  return (
    <div
      role="button"
      tabIndex={0}
      className="fixed inset-0 z-50 flex items-center justify-center bg-overlay backdrop-blur-sm"
      onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}
      onKeyDown={(e) => { if (e.key === 'Escape') onClose(); }}
    >
      <div className="bg-surface-raised rounded-2xl shadow-2xl w-full max-w-2xl max-h-[85vh] overflow-hidden flex flex-col mx-4">
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-border bg-surface-subtle">
          <div>
            <h2 className="text-lg font-bold text-ink">Plan Design Summary</h2>
            <p className="text-xs text-ink-muted mt-0.5">Read-only view of the DC plan configuration</p>
          </div>
          <button
            onClick={onClose}
            className="p-2 hover:bg-surface-disabled rounded-lg transition-colors"
          >
            <X size={18} className="text-ink-muted" />
          </button>
        </div>

        {/* Content */}
        <div className="overflow-y-auto flex-1 px-6 py-5 space-y-6">

          {/* Grandfathered / Multi-Design Assignment */}
          {assignedDesigns && (
            <section>
              <SectionHeader icon={Users} title={assignedDesigns.length > 1 ? 'Plan Designs (Grandfathered)' : 'Assigned Plan Design'} />
              <div className="overflow-x-auto rounded-lg border border-border">
                <table className="min-w-full text-xs">
                  <thead className="bg-surface-subtle text-left text-ink-muted">
                    <tr>
                      <th className="p-2 font-medium">Employees</th>
                      <th className="p-2 font-medium">Design</th>
                      <th className="p-2 font-medium">Employer Match</th>
                      <th className="p-2 font-medium">Core Contribution</th>
                    </tr>
                  </thead>
                  <tbody>
                    {assignedDesigns.map(design => (
                      <tr key={`${design.who}-${design.id}`} className="border-t border-border align-top">
                        <td className="p-2 text-ink">{design.who}</td>
                        <td className="p-2 font-mono text-ink">{design.id}</td>
                        <td className="p-2 text-ink-muted">{design.match}</td>
                        <td className="p-2 text-ink-muted">{design.core}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="mt-2 text-xs text-ink-muted">
                The match and core sections below show the formula on the DC Plan page. A group receives it only where this table says so.
              </p>
            </section>
          )}

          {/* Auto-Enrollment */}
          <section>
            <SectionHeader icon={Settings} title="Auto-Enrollment">
              <StatusBadge enabled={dc.auto_enroll ?? false} />
            </SectionHeader>
            <dl className="grid grid-cols-6 gap-x-4 gap-y-3">
              <Field label="Eligibility Period" value={dc.eligibility_months ?? '--'} suffix="months" />
              <Field label="Default Deferral Rate" value={dc.default_deferral_percent ?? '--'} suffix="%" />
              {dc.auto_enroll && (
                <>
                  <Field label="Enrollment Window" value={dc.auto_enroll_window_days ?? '--'} suffix="days" />
                  <Field label="Opt-Out Grace Period" value={dc.auto_enroll_opt_out_grace_period ?? '--'} suffix="days" />
                  <Field label="Enrollment Scope" value={formatScope(dc.auto_enroll_scope)} />
                  <Field label="Hire Date Cutoff" value={dc.auto_enroll_hire_date_cutoff || '--'} />
                </>
              )}
              <Field label="New Hire Voluntary Enrollment %" value={dc.voluntary_enrollment_rate != null ? `${(dc.voluntary_enrollment_rate * 100).toFixed(0)}` : 'Default'} suffix={dc.voluntary_enrollment_rate != null ? '%' : ''} />
              <Field label="New Hire Opt-Out %" value={dc.new_hire_opt_out_rate != null ? `${(dc.new_hire_opt_out_rate * 100).toFixed(0)}` : 'Default'} suffix={dc.new_hire_opt_out_rate != null ? '%' : ''} />
            </dl>
          </section>

          {/* Employer Match Formula */}
          <section>
            <SectionHeader icon={Zap} title={assignedDesigns ? 'Employer Match Formula on the DC Plan page' : 'Employer Match Formula'}>
              <StatusBadge enabled={matchOn} />
            </SectionHeader>
            {!matchOff && (
              <div className="space-y-3">
                <dl className="grid grid-cols-6 gap-x-4 gap-y-3">
                  <Field label="Match Calculation Mode" value={formatMatchMode(matchMode)} />
                </dl>

                {/* Deferral-based tiers */}
                {matchMode === 'deferral_based' && matchTiers.length > 0 && (
                  <div className="bg-surface-subtle rounded-lg border border-border p-3">
                    <p className="text-xs font-medium text-ink-muted mb-2">Match Tiers</p>
                    <div className="space-y-1">
                      {matchTiers.map((t: any, i: number) => (
                        <div key={i} className="flex items-center gap-2 text-xs text-ink-muted">
                          <span className="text-ink-subtle w-4">{i + 1}.</span>
                          <span>{toPercent(t.employee_min)}% to {toPercent(t.employee_max)}% deferrals</span>
                          <span className="text-ink-subtle">&rarr;</span>
                          <span className="font-medium">{toPercent(t.match_rate)}% match</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {/* Tenure-based tiers */}
                {matchMode === 'tenure_based' && tenureMatchTiers.length > 0 && (
                  <div className="bg-surface-subtle rounded-lg border border-border p-3">
                    <p className="text-xs font-medium text-ink-muted mb-2">Tenure Match Tiers</p>
                    <div className="space-y-1">
                      {tenureMatchTiers.map((t: any, i: number) => (
                        <div key={i} className="flex items-center gap-2 text-xs text-ink-muted">
                          <span className="text-ink-subtle w-4">{i + 1}.</span>
                          <span>{t.min_years} to {t.max_years ?? '\u221E'} yrs</span>
                          <span className="text-ink-subtle">&rarr;</span>
                          <span className="font-medium">{toPercent(t.match_rate)}% match, max {toPercent(t.max_deferral_pct)}% def</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {/* Points-based tiers */}
                {matchMode === 'points_based' && pointsMatchTiers.length > 0 && (
                  <div className="bg-surface-subtle rounded-lg border border-border p-3">
                    <p className="text-xs font-medium text-ink-muted mb-2">Points Match Tiers</p>
                    <p className="text-[10px] text-ink-muted mb-2">Points = age reached by December 31 + whole years of tenure</p>
                    <div className="space-y-1">
                      {pointsMatchTiers.map((t: any, i: number) => (
                        <div key={i} className="flex items-center gap-2 text-xs text-ink-muted">
                          <span className="text-ink-subtle w-4">{i + 1}.</span>
                          <span>{t.min_points} to {t.max_points ?? '\u221E'} pts</span>
                          <span className="text-ink-subtle">&rarr;</span>
                          <span className="font-medium">{toPercent(t.match_rate)}% match, max {toPercent(t.max_deferral_pct)}% def</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </section>

          {/* Match Eligibility Requirements */}
          <section>
            <SectionHeader icon={Clock} title="Match Eligibility Requirements" />
            <dl className="grid grid-cols-6 gap-x-4 gap-y-3">
              <Field label="Min. Tenure" value={dc.match_min_tenure_years ?? 0} suffix="years" />
              <Field label="Min. Annual Hours" value={dc.match_min_hours_annual ?? 0} suffix="hours" />
              {matchHiredOnOrAfter && (
                <div className="sm:col-span-6">
                  <dt className="text-xs font-medium text-ink-muted">Hire Date Limit</dt>
                  <dd className="mt-0.5 text-sm text-ink">
                    Applies only to employees hired on or after {matchHiredOnOrAfter}
                  </dd>
                </div>
              )}
              <div className="sm:col-span-6">
                <dt className="text-xs font-medium text-ink-muted">Last Day Working Rule</dt>
                <dd className="mt-0.5 text-sm text-ink">
                  {dc.match_require_year_end_active
                    ? 'Enabled \u2014 only employees active at year-end receive match'
                    : 'Disabled \u2014 terminated employees may still receive match'}
                </dd>
              </div>
            </dl>
          </section>

          {/* Employer Core Contribution */}
          <section>
            <SectionHeader icon={ShieldCheck} title={assignedDesigns ? 'Employer Core Contribution on the DC Plan page' : 'Employer Core (Non-Elective) Contribution'}>
              <StatusBadge enabled={coreOn} />
            </SectionHeader>
            {coreOn && (
              <div className="space-y-3">
                <dl className="grid grid-cols-6 gap-x-4 gap-y-3">
                  <Field label="Contribution Type" value={formatCoreType(coreStatus)} />
                  {coreStatus === 'flat' && (
                    <Field label="Core Rate" value={dc.core_contribution_rate_percent ?? '--'} suffix="%" />
                  )}
                </dl>

                {/* Graded schedule */}
                {coreStatus === 'graded_by_service' && coreGradedSchedule.length > 0 && (
                  <div className="bg-surface-subtle rounded-lg border border-border p-3">
                    <p className="text-xs font-medium text-ink-muted mb-2">Graded Core Schedule</p>
                    <div className="space-y-1">
                      {coreGradedSchedule.map((t: any, i: number) => (
                        <div key={i} className="flex items-center gap-2 text-xs text-ink-muted">
                          <span className="text-ink-subtle w-4">{i + 1}.</span>
                          <span>{t.service_years_min} to {t.service_years_max ?? '\u221E'} years</span>
                          <span className="text-ink-subtle">&rarr;</span>
                          <span className="font-medium">{toPercent(t.contribution_rate)}%</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {/* Points-based schedule */}
                {coreStatus === 'points_based' && corePointsSchedule.length > 0 && (
                  <div className="bg-surface-subtle rounded-lg border border-border p-3">
                    <p className="text-xs font-medium text-ink-muted mb-2">Points Core Schedule</p>
                    <p className="text-[10px] text-ink-muted mb-2">Points = age reached by December 31 + whole years of tenure</p>
                    {dc.core_points_min_service_years != null && (
                      <p className="text-xs text-ink-muted mb-2">
                        {dc.core_points_pre_service_rate ?? '--'}% until {dc.core_points_min_service_years} years of service, then:
                      </p>
                    )}
                    <div className="space-y-1">
                      {corePointsSchedule.map((t: any, i: number) => (
                        <div key={i} className="flex items-center gap-2 text-xs text-ink-muted">
                          <span className="text-ink-subtle w-4">{i + 1}.</span>
                          <span>{t.min_points} to {t.max_points ?? '\u221E'} pts</span>
                          <span className="text-ink-subtle">&rarr;</span>
                          <span className="font-medium">{toPercent(t.contribution_rate)}%</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {coreStatus === 'age_banded' && coreAgeSchedule.length > 0 && (
                  <div className="bg-surface-subtle rounded-lg border border-border p-3">
                    <p className="text-xs font-medium text-ink-muted mb-2">Age-Banded Core Schedule</p>
                    <p className="text-[10px] text-ink-muted mb-2">Annual age; [min, max) intervals.</p>
                    <div className="space-y-1">
                      {coreAgeSchedule.map((t: any, i: number) => (
                        <div key={i} className="flex items-center gap-2 text-xs text-ink-muted">
                          <span className="text-ink-subtle w-4">{i + 1}.</span>
                          <span>Age {t.min_age} to {t.max_age ?? '∞'}</span>
                          <span className="text-ink-subtle">→</span>
                          <span className="font-medium">{toPercent(t.contribution_rate)}%</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {/* §401(l) integration — shown for any core status, since it
                    modifies the resolved base rate rather than replacing it. */}
                {dc.core_integration_enabled && (
                  <div className="bg-surface-subtle rounded-lg border border-border p-3">
                    <p className="text-xs font-medium text-ink-muted mb-2">Social Security Integration</p>
                    <div className="space-y-1 text-xs text-ink-muted">
                      <div className="flex items-center gap-2">
                        <span className="text-ink-muted">Integration level</span>
                        <span className="text-ink-subtle">→</span>
                        <span className="font-medium">{formatIntegrationLevel(dc)}</span>
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="text-ink-muted">Disparity rate</span>
                        <span className="text-ink-subtle">→</span>
                        <span className="font-medium">{toPercent(dc.core_integration_disparity_rate)}%</span>
                      </div>
                      <p className="text-[10px] text-ink-muted pt-1">
                        Applied to compensation above the level, on top of the base rate.
                      </p>
                    </div>
                  </div>
                )}

                {/* Core eligibility */}
                <dl className="grid grid-cols-6 gap-x-4 gap-y-3">
                  <Field label="Min. Tenure" value={dc.core_min_tenure_years ?? 0} suffix="years" />
                  <Field label="Min. Annual Hours" value={dc.core_min_hours_annual ?? 0} suffix="hours" />
                  {coreHiredOnOrAfter && (
                    <div className="sm:col-span-6">
                      <dt className="text-xs font-medium text-ink-muted">Hire Date Limit</dt>
                      <dd className="mt-0.5 text-sm text-ink">
                        Applies only to employees hired on or after {coreHiredOnOrAfter}
                      </dd>
                    </div>
                  )}
                  <div className="sm:col-span-6">
                    <dt className="text-xs font-medium text-ink-muted">Last Day Working Rule</dt>
                    <dd className="mt-0.5 text-sm text-ink">
                      {dc.core_require_year_end_active
                        ? 'Enabled \u2014 only employees active at year-end receive core'
                        : 'Disabled \u2014 terminated employees may still receive core'}
                    </dd>
                  </div>
                </dl>
              </div>
            )}
            {!dc.core_enabled && coreHiredOnOrAfter && (
              <dl className="grid grid-cols-6 gap-x-4 gap-y-3">
                <div className="sm:col-span-6">
                  <dt className="text-xs font-medium text-ink-muted">Hire Date Limit</dt>
                  <dd className="mt-0.5 text-sm text-ink">
                    Applies only to employees hired on or after {coreHiredOnOrAfter}
                  </dd>
                </div>
              </dl>
            )}
          </section>

          {/* Auto-Escalation */}
          <section>
            <SectionHeader icon={TrendingUp} title="Auto-Escalation">
              <StatusBadge enabled={dc.auto_escalation ?? false} />
            </SectionHeader>
            {dc.auto_escalation && (
              <dl className="grid grid-cols-6 gap-x-4 gap-y-3">
                <Field label="Annual Increase" value={dc.escalation_rate_percent ?? '--'} suffix="%" />
                <Field label="Escalation Cap" value={dc.escalation_cap_percent ?? '--'} suffix="%" />
                <Field label="Effective Date" value={dc.escalation_effective_day || '--'} suffix="(MM-DD)" />
                <Field label="First Escalation Delay" value={dc.escalation_delay_years ?? '--'} suffix="years" />
                <Field label="Hire Date Cutoff" value={dc.escalation_hire_date_cutoff || '--'} />
              </dl>
            )}
          </section>
        </div>

        {/* Footer */}
        <div className="px-6 py-3 border-t border-border bg-surface-subtle flex justify-end">
          <button
            onClick={onClose}
            className="px-4 py-2 text-sm font-medium text-ink-muted bg-surface-raised border border-border-strong rounded-lg hover:bg-surface-subtle transition-colors"
          >
            Close
          </button>
        </div>
      </div>
    </div>
  );
}
