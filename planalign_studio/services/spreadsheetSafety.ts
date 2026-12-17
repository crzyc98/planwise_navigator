/**
 * Neutralize strings that spreadsheet apps (Excel, Sheets, Calc) would
 * otherwise evaluate as formulas when exported to CSV or pasted as TSV.
 */

// Spreadsheet apps read text as a formula when it starts with a tab, carriage
// return or newline, or when the first character after any leading spaces,
// tabs, line breaks or byte-order mark is =, +, - or @ (or the full-width form
// of one). Mirrors _FORMULA_START in
// planalign_core/spreadsheet_safety.py; keep the two in step.
const FORMULA_PREFIX_RE = /^(?:[\t\r\n]|[ \t\r\n\ufeff]*[=+\-@\uff1d\uff0b\uff0d\uff20])/;

/** Prefix formula-triggering strings with an apostrophe so they stay text. */
export function neutralizeFormula(value: string): string {
  return FORMULA_PREFIX_RE.test(value) ? `'${value}` : value;
}

/**
 * Format a single CSV cell: neutralize formula-leading strings and quote
 * whenever RFC 4180 requires it. Numeric values stay numeric (e.g. -5 is
 * never prefixed).
 */
export function csvCell(value: string | number): string {
  if (typeof value === 'number') {
    return String(value);
  }
  const safe = neutralizeFormula(value);
  return /[",\n\r]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe;
}

/**
 * Format a single tab-separated cell for clipboard paste into spreadsheets.
 * Neutralizes formula-leading strings while leaving numbers untouched.
 */
export function tsvCell(value: string | number): string {
  if (typeof value === 'number') {
    return String(value);
  }
  const safe = neutralizeFormula(value);
  return /[\t"\n\r]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe;
}

/**
 * Format an array of row records as tab-separated values with formula-safe
 * headers and cells, preserving key order across all rows.
 */
export function formatRowsAsTsv(rows: ReadonlyArray<object>): string {
  if (rows.length === 0) return '';
  const headers = Array.from(new Set(rows.flatMap(row => Object.keys(row))));
  const formatValue = (value: unknown): string => {
    if (value === null || value === undefined) return '';
    if (typeof value === 'number' || typeof value === 'string') return tsvCell(value);
    return tsvCell(String(value));
  };
  return [
    headers.map(h => tsvCell(h)).join('\t'),
    ...rows.map(row => {
      const record = row as Record<string, unknown>;
      return headers.map(h => formatValue(record[h])).join('\t');
    }),
  ].join('\n');
}
