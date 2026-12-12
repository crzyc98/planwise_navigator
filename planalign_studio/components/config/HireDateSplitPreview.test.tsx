import { renderToStaticMarkup } from 'react-dom/server';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  HireDateSplitCard,
  HireDateSplitPreview,
  isEnforceContractsEnabled,
  isValidIsoDate,
} from './HireDateSplitPreview';
import { useConfigContext, type ConfigContextType } from './ConfigContext';
import { DEFAULT_FORM_DATA } from './constants';
import type { HireDateSplitPreview as HireDateSplitData } from '../../services/api';

vi.mock('./ConfigContext', () => ({ useConfigContext: vi.fn() }));
vi.mock('../../services/api', () => ({ analyzeHireDateSplit: vi.fn() }));

const SAMPLE_PREVIEW: HireDateSplitData = {
  cutoff_date: '2013-01-01',
  population: 'Active census employees',
  pay_column: 'employee_gross_compensation',
  total_headcount: 100,
  total_pay: 5_000_000,
  hired_before: { headcount: 60, pay: 3_200_000, pay_share: 0.64 },
  hired_on_or_after: { headcount: 37, pay: 1_600_000, pay_share: 0.32 },
  missing_hire_date: { headcount: 3, pay: 200_000, pay_share: 0.04 },
  census_rows_missing_hire_date: 3,
};

function mockContext(overrides: {
  censusDataPath?: string;
  resolvedEngineVariables?: Record<string, unknown>;
} = {}) {
  const context = {
    activeWorkspace: { id: 'ws-1' },
    formData: {
      ...DEFAULT_FORM_DATA,
      censusDataPath: overrides.censusDataPath ?? 'data/census.parquet',
    },
    resolvedEngineVariables: overrides.resolvedEngineVariables ?? {},
  };
  vi.mocked(useConfigContext).mockReturnValue(context as unknown as ConfigContextType);
}

describe('isValidIsoDate', () => {
  it('accepts strict YYYY-MM-DD calendar dates and rejects invalid or partial dates', () => {
    expect(isValidIsoDate('2013-01-01')).toBe(true);
    expect(isValidIsoDate('2024-02-29')).toBe(true);
    expect(isValidIsoDate('')).toBe(false);
    expect(isValidIsoDate('2023-02-29')).toBe(false);
    expect(isValidIsoDate('2013-1-1')).toBe(false);
    expect(isValidIsoDate('01/01/2013')).toBe(false);
    expect(isValidIsoDate('2013-01-01T00:00:00')).toBe(false);
  });
});

describe('isEnforceContractsEnabled', () => {
  it('defaults to true and respects setup.enforce_contracts and resolved engine vars', () => {
    expect(isEnforceContractsEnabled({})).toBe(true);
    expect(isEnforceContractsEnabled({ setup: { enforce_contracts: false } })).toBe(false);
    expect(isEnforceContractsEnabled({ setup: { enforce_contracts: true } }, { enforce_contracts: false })).toBe(true);
    expect(isEnforceContractsEnabled({}, { enforce_contracts: false })).toBe(false);
  });
});

describe('HireDateSplitPreview', () => {
  beforeEach(() => vi.clearAllMocks());

  it('renders nothing when the date is blank or invalid', () => {
    mockContext();
    expect(
      renderToStaticMarkup(<HireDateSplitPreview kind="Core" cutoffDate="" config={{}} />),
    ).toBe('');
    expect(
      renderToStaticMarkup(<HireDateSplitPreview kind="Match" cutoffDate="2023-02-29" config={{}} />),
    ).toBe('');
  });

  it('guides the user when a valid date is entered without a census', () => {
    mockContext({ censusDataPath: '' });
    const html = renderToStaticMarkup(
      <HireDateSplitPreview kind="Core" cutoffDate="2013-01-01" config={{}} />,
    );
    expect(html).toContain('Choose a census in Data Sources to preview');
  });

  it('shows a loading status when a valid date and census path are present', () => {
    mockContext({ censusDataPath: 'scenarios/s1/data/census.parquet' });
    const html = renderToStaticMarkup(
      <HireDateSplitPreview kind="Match" cutoffDate="2013-01-01" config={{}} />,
    );
    expect(html).toContain('role="status"');
    expect(html).toContain('Checking today&#x27;s census…');
  });
});

describe('HireDateSplitCard', () => {
  it('displays headcount, pay, share of total pay, population, pay column, and non-projection wording', () => {
    const html = renderToStaticMarkup(
      <HireDateSplitCard
        preview={{
          ...SAMPLE_PREVIEW,
          missing_hire_date: { headcount: 0, pay: 0, pay_share: 0 },
          census_rows_missing_hire_date: 0,
        }}
        benefitLabel="core contribution"
        enforceContracts
        pending={false}
      />,
    );
    expect(html).toContain('Today&#x27;s census split');
    expect(html).toContain('Hired before 2013-01-01: 60 people · $3,200,000 (64.0% of total pay)');
    expect(html).toContain('Hired on or after 2013-01-01: 37 people · $1,600,000 (32.0% of total pay)');
    expect(html).toContain('No hire date: 0 people · $0 (0.0% of total pay)');
    expect(html).toContain('Population: Active census employees (100).');
    expect(html).toContain('Pay column: employee_gross_compensation ($5,000,000 total, including employees with no hire date).');
    expect(html).toContain('Split of today&#x27;s census, not projected eligibility.');
    expect(html).not.toContain('role="alert"');
  });

  it('warns that missing hire dates stop the run at staging by default', () => {
    const html = renderToStaticMarkup(
      <HireDateSplitCard
        preview={SAMPLE_PREVIEW}
        benefitLabel="core contribution"
        enforceContracts
        pending={false}
      />,
    );
    expect(html).toContain('role="alert"');
    expect(html).toContain('3 people on today&#x27;s census have no hire date, counting people the run does not start with.');
    expect(html).toContain('stops the run at staging');
    expect(html).toContain('setup.enforce_contracts: false');
    expect(html).toContain('receive no core contribution');
  });

  it('warns that missing hire dates get no match when setup.enforce_contracts is false', () => {
    const html = renderToStaticMarkup(
      <HireDateSplitCard
        preview={{
          ...SAMPLE_PREVIEW,
          missing_hire_date: { headcount: 1, pay: 50_000, pay_share: 0.01 },
          census_rows_missing_hire_date: 1,
        }}
        benefitLabel="employer match"
        enforceContracts={false}
        pending={true}
      />,
    );
    expect(html).toContain('Updating…');
    expect(html).toContain('role="alert"');
    expect(html).toContain('1 person on today&#x27;s census has no hire date, counting people the run does not start with.');
    expect(html).toContain('With setup.enforce_contracts: false, the run will not stop at staging and those employees will receive no employer match.');
  });

  it('warns when only people the run does not start with are missing a hire date', () => {
    const html = renderToStaticMarkup(
      <HireDateSplitCard
        preview={{
          ...SAMPLE_PREVIEW,
          missing_hire_date: { headcount: 0, pay: 0, pay_share: 0 },
          census_rows_missing_hire_date: 30,
        }}
        benefitLabel="core contribution"
        enforceContracts
        pending={false}
      />,
    );
    expect(html).toContain('No hire date: 0 people');
    expect(html).toContain('role="alert"');
    expect(html).toContain('30 people on today&#x27;s census have no hire date');
  });

  it('handles a census without a pay column', () => {
    const html = renderToStaticMarkup(
      <HireDateSplitCard
        preview={{
          ...SAMPLE_PREVIEW,
          pay_column: null,
          total_pay: 0,
          hired_before: { headcount: 60, pay: 0, pay_share: 0 },
          hired_on_or_after: { headcount: 40, pay: 0, pay_share: 0 },
          missing_hire_date: { headcount: 0, pay: 0, pay_share: 0 },
          census_rows_missing_hire_date: 0,
        }}
        benefitLabel="core contribution"
        enforceContracts
        pending={false}
      />,
    );
    expect(html).toContain('The census has no employee_gross_compensation column, so pay is not shown.');
    expect(html).toContain('Hired before 2013-01-01: 60 people');
    expect(html).not.toContain('of total pay');
  });
});
