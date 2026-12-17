import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { csvCell, formatRowsAsTsv, neutralizeFormula, tsvCell } from './spreadsheetSafety';

interface SharedCase {
  name: string;
  input: string;
  expected: string;
}

// The same cases the Python helper test reads (tests/unit/test_spreadsheet_safety.py).
const SHARED_CASES = (JSON.parse(readFileSync(
  fileURLToPath(new URL('../../tests/fixtures/spreadsheet_safety_cases.json', import.meta.url)),
  'utf8',
)) as { cases: SharedCase[] }).cases;

describe('neutralizeFormula', () => {
  it.each(SHARED_CASES)('$name', ({ input, expected }) => {
    expect(neutralizeFormula(input)).toBe(expected);
  });
});

describe('csvCell', () => {
  it('neutralizes formula-leading strings and quotes when required', () => {
    expect(csvCell('=1+1')).toBe("'=1+1");
    expect(csvCell('=HYPERLINK("http://example.invalid","x")')).toBe(
      '"\'=HYPERLINK(""http://example.invalid"",""x"")"',
    );
    expect(csvCell('+100')).toBe("'+100");
    expect(csvCell('-5')).toBe("'-5");
    expect(csvCell('@A1')).toBe("'@A1");
    expect(csvCell('\tfoo')).toBe("'\tfoo");
    expect(csvCell('\rfoo')).toBe('"\'\rfoo"');
  });

  it('keeps numeric values unchanged, including negatives', () => {
    expect(csvCell(-5)).toBe('-5');
    expect(csvCell(-12.34)).toBe('-12.34');
    expect(csvCell(0)).toBe('0');
    expect(csvCell(2025)).toBe('2025');
  });

  it('quotes strings containing commas, quotes, or newlines without altering safe values', () => {
    expect(csvCell('SAMPLE-0001')).toBe('SAMPLE-0001');
    expect(csvCell('a,b')).toBe('"a,b"');
    expect(csvCell('say "hi"')).toBe('"say ""hi"""');
    expect(csvCell('line1\nline2')).toBe('"line1\nline2"');
  });
});

describe('tsvCell', () => {
  it('neutralizes formula-leading strings while leaving numbers and commas plain', () => {
    expect(tsvCell('=1+1')).toBe("'=1+1");
    expect(tsvCell('=HYPERLINK("http://example.invalid","x")')).toBe(
      '"\'=HYPERLINK(""http://example.invalid"",""x"")"',
    );
    expect(tsvCell(-5)).toBe('-5');
    expect(tsvCell('a,b')).toBe('a,b');
    expect(tsvCell('a\tb')).toBe('"a\tb"');
    expect(tsvCell('\t=1+1')).toBe('"\'\t=1+1"');
    expect(tsvCell('  =1+1')).toBe("'  =1+1");
    expect(tsvCell('\n=1+1')).toBe('"\'\n=1+1"');
  });
});

describe('formatRowsAsTsv', () => {
  it('returns an empty string for an empty array', () => {
    expect(formatRowsAsTsv([])).toBe('');
  });

  it('formats heterogeneous rows with formula-safe headers and cells', () => {
    const tsv = formatRowsAsTsv([
      { year: 2026, headcount: 100, note: '=SUM(A1)' },
      { year: 2027, headcount: 105, note: null, extra: 'ok' },
    ]);
    expect(tsv).toBe(
      "year\theadcount\tnote\textra\n"
      + "2026\t100\t'=SUM(A1)\t\n"
      + '2027\t105\t\tok',
    );
  });
});
