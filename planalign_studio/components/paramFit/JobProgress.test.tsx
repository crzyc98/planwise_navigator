import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { ParamFitJob } from '../../services/api';
import { JobProgress } from './JobProgress';

// JobProgress reads only these fields; the rest of a job is irrelevant here.
function job(overrides: Partial<ParamFitJob>): ParamFitJob {
  const base = {
    job_id: 'fit_1',
    mode: 'fit',
    status: 'completed',
    error: null,
    result: null,
    progress: { stage: 'writing_pack', index: null, total: null, seed: null, updated_at: null },
  } satisfies Partial<ParamFitJob>;
  return { ...base, ...overrides } as ParamFitJob;
}

describe('JobProgress', () => {
  it('says why a completed job has no results', () => {
    const html = renderToStaticMarkup(
      <JobProgress
        workspaceId="w"
        job={job({ error: { kind: 'unexpected', message: 'The pack cannot be read.', status: 409, failed_seed: null, failed_year: null } })}
        onChanged={() => undefined}
      />,
    );
    expect(html).toContain('Results unavailable');
    expect(html).toContain('The pack cannot be read.');
  });

  it('shows nothing for a completed job without an error', () => {
    const html = renderToStaticMarkup(<JobProgress workspaceId="w" job={job({})} onChanged={() => undefined} />);
    expect(html).toBe('');
  });
});
