import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import ReportExportButtons from './ReportExportButtons';
import { EXPORT_WAITING } from './reportExport';

const render = (holdReason?: string | null) => renderToStaticMarkup(
  <ReportExportButtons onExport={() => undefined} busy={null} holdReason={holdReason} />,
);

describe('ReportExportButtons', () => {
  it('disables both formats and says why while the page is held', () => {
    const html = render(EXPORT_WAITING);
    expect(html.match(/disabled=""/g)).toHaveLength(2);
    expect(html).toMatch(/role="status"[^>]*>Exports are waiting for the figures to update\./);
  });

  it('enables both formats otherwise', () => {
    for (const reason of [null, undefined]) expect(render(reason)).not.toContain('disabled=""');
  });
});
