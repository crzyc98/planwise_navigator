# Scenario comparison in Studio

This guide covers how Studio compares scenarios: the comparison data and its
errors, the Winners & Losers view, and the Cost Comparison exports.

## Comparison data and errors

`GET /api/workspaces/{workspace_id}/comparison` compares all requested scenarios.
If any database is missing, unreadable, corrupt, lacks a required table/column,
or has no snapshot results, the endpoint returns HTTP 409 with
`detail.scenario_id` and `detail.reason`. It returns no partial comparison or
summary deltas. The service raises `ComparisonDataError` for these failures.
Completed scenario status alone does not establish that results remain readable.

Older snapshots missing only `prorated_annual_compensation` can still be compared.
Their workforce `avg_compensation` and DC plan `employer_cost_rate` values and
deltas are `null`. Other query failures still fail the comparison. Successfully
observed zeroes remain zero and can produce a legitimate −100% delta.

### Effective year

Cost Comparison's **Effective year** sets the year every non-anchor scenario's
design takes effect (#791). For each year before it, those scenarios show the
anchor's figures, read from the anchor's run; from that year on they show their
own. Charts, tables, totals, cumulative views and differences from the anchor all
use the combined years. A year the supplying run did not simulate shows as
unavailable, and so does every total that needs it. The default is the first
simulation year, which leaves the page and every export exactly as before.

Each run still uses its own design from the first year, so this is an
approximation. Match and core formula changes are close to exact. Auto-enrollment,
deferral escalation, eligibility and vesting changes are not: the scenario's run
has built up participation and vesting history a mid-run switch wouldn't have
yet. When a scenario's archived run settings differ from the anchor's in any of
those, or can't be read, the page shows a warning, and the exports carry it as an
`accuracy_note` (metadata) or **Accuracy note** (summary workbook). A later
effective year can't yet be combined with grandfathering or net of forfeitures;
the page and the API reject the combination.

The API takes `anchor=<id>&effective_year=<year>` on
`GET .../analytics/dc-plan/compare` and `GET .../analytics/compare/export`, and
`view.effective_year` on `POST .../analytics/compare/summary-export`.

Run the synthetic regression tests against disposable databases:

```bash
python3 scripts/dev.py -- python -m pytest tests/test_comparison_read_failures.py \
  tests/test_comparison_dc_plan.py tests/api/test_cost_comparison_effective_year.py -q
```

## Winners and losers

Winners & Losers compares employer match plus core contributions for active
employees present in both selected scenarios in their latest shared snapshot
year. Employees active in only one scenario are excluded from counts, dollar
totals, averages, and employee detail. Age and tenure groups use Plan A's
demographics; missing bands appear as `Unknown`.

Each employee's Plan A and Plan B total is rounded to cents using half-up
rounding before calculating the delta (Plan B minus Plan A). Positive deltas
are winners, negative deltas are losers, and zero deltas are neutral. Total
increases sum positive deltas; total decreases sum negative deltas and are
displayed as signed amounts. Their sum is net contribution change. Average
change divides net change by all compared employees, including neutral
employees, and rounds to cents. An empty compared population has zero dollar
totals and a zero average. Band and heatmap totals reconcile to the overall
totals for the same population and year.

Click a band label, heatmap cell, or **View all compared employees** to open
read-only detail. Pages contain up to 25 employees in employee ID order and
show Plan A, Plan B, and delta. Group totals describe the entire filtered
population, not only the displayed page. Employee IDs link to the existing
two-scenario timeline workflow; detail adds no name or SSN fields.

The summary and detail include the selected run IDs and comparison year.
Legacy results explicitly report unavailable run IDs. Timeline links open the
scenarios' currently selected results. If a selected run or comparison year
changes between summary and drilldown, the detail API returns HTTP 409; refresh
the comparison to load the new evidence.

API:

- `GET /api/workspaces/{workspace_id}/analytics/winners-losers?plan_a=...&plan_b=...`
- `GET /api/workspaces/{workspace_id}/analytics/winners-losers/employees`
  with `plan_a`, `plan_b`, `comparison_year`, and both run IDs returned by the
  summary (`plan_a_run_id`, `plan_b_run_id`; omit IDs for legacy results).
  Optional `age_band` and `tenure_band` filters intersect. Pagination uses
  `offset` (default 0) and `limit` (default 25, maximum 100).

Service/API tests create disposable synthetic DuckDB databases under pytest's
temporary directory. They never write to the shared development database.

```bash
python3 scripts/dev.py -- python -m pytest tests/test_winners_losers.py \
  tests/api/test_openapi_contract.py -q
npm run typecheck --prefix planalign_studio
npm run test --prefix planalign_studio -- components/WinnersLosersDetails.test.tsx
```

## Exports

Select scenarios on Cost Comparison, then choose **Excel**, **Tableau**, or
**Parquet** to download their full workforce snapshots, census, and export metadata.

Parquet downloads a ZIP containing `workforce_snapshot.parquet`, `census.parquet`,
and `metadata.parquet`. Extract the archive to read each dataset with DuckDB,
pandas, or another Parquet reader. Decimal, date, and timestamp types are preserved,
and the export has no Excel sheet row limit.

Workforce rows include Studio `scenario_name` and `scenario_id` labels across all
simulation years. The census is included once only when the selected runs contain
identical census tables (schema, values, and duplicate counts). Otherwise census
rows include scenario labels, even when the runs used the same file path before
and after an upload was replaced. The comparison reads the archived database
tables; it does not reopen the current workspace census.

Metadata records the workspace, export time, selected run IDs, and census paths
from each selected run's archived configuration. Census paths are blank when that
historical configuration is unavailable; current scenario settings are not used
as a substitute.

The exports follow the [effective year](#effective-year) rule. Excel, Tableau and
Parquet take each non-anchor scenario's snapshot rows before the effective year
from the anchor's run, labelled with the scenario's name. Their metadata adds
`effective_year` and, per scenario, a `supplied_by` row naming the run behind each
range of years. The summary workbook adds an **Effective year** row to its Notes
sheet.

The API accepts `format=parquet` at
`GET /api/workspaces/{workspace_id}/analytics/compare/export?scenarios=<ids>`
and returns `application/zip`. Source databases are opened read-only, and temporary
export files are removed after the download.

Validate with disposable synthetic databases:

```bash
python3 scripts/dev.py -- python -m pytest tests/api/test_comparison_export.py \
  tests/api/test_cost_comparison_effective_year.py tests/api/test_openapi_contract.py -q
npm --prefix planalign_studio run typecheck
npm --prefix planalign_studio run build
```
