/**
 * Resolve effective core and match hire-date cutoffs from a merged scenario config.
 *
 * Mirrors `validate_core_hired_on_or_after` / `validate_match_hired_on_or_after`
 * in `planalign_orchestrator/config/workforce.py`: when `dc_plan.<key>` is
 * present, it wins (null or blank clears an inherited engine value); otherwise
 * `<engine_section>.eligibility.hired_on_or_after` applies.
 */

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function nonEmptyDate(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

export function effectiveHiredOnOrAfter(
  config: Record<string, unknown> | null | undefined,
  kind: 'core' | 'match',
): string | null {
  const root = asRecord(config);
  if (!root) return null;

  const dc = asRecord(root.dc_plan);
  const dcKey = kind === 'core' ? 'core_hired_on_or_after' : 'match_hired_on_or_after';
  if (dc && Object.prototype.hasOwnProperty.call(dc, dcKey)) {
    return nonEmptyDate(dc[dcKey]);
  }

  const sectionKey = kind === 'core' ? 'employer_core_contribution' : 'employer_match';
  const section = asRecord(root[sectionKey]);
  const eligibility = asRecord(section?.eligibility);
  return nonEmptyDate(eligibility?.hired_on_or_after);
}

function contributionOff(root: Record<string, unknown>, kind: 'core' | 'match'): boolean {
  const dc = asRecord(root.dc_plan) ?? {};
  if (kind === 'core' && dc.core_status === 'none') return true;
  const enabled = dc[`${kind}_enabled`];
  if (typeof enabled === 'boolean') return !enabled;
  const section = asRecord(root[kind === 'core' ? 'employer_core_contribution' : 'employer_match']);
  return section?.enabled === false || section?.status === 'none';
}

/** The hire-date limit to state for a contribution, or null when it is unset or the contribution is off. */
export function displayedHiredOnOrAfter(
  config: Record<string, unknown> | null | undefined,
  kind: 'core' | 'match',
): string | null {
  const root = asRecord(config);
  return root && !contributionOff(root, kind) ? effectiveHiredOnOrAfter(root, kind) : null;
}
