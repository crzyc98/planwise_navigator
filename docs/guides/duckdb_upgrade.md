# DuckDB compatibility contract

The current DuckDB, dbt-core and dbt-duckdb pins are in `pyproject.toml`. Every DuckDB upgrade must preserve the simulation contract first fixed under DuckDB 1.1.3 rather than accept new seeded decisions or rounding results. The rules below keep it stable.

## Compatibility rules

- Incremental dates, hire counts, and escalation amounts have their final types from year one. The error-level `assert_stable_incremental_column_types` test guards the eight affected columns. The multi-year suite also requires no `__dbt_alter` statements in its isolated dbt logs.
- Use `PLANALIGN_HASH` for simulation decisions, placeholder identifiers, and deterministic event identifiers. DuckDB documents built-in `HASH` as version-dependent. The dbt startup hook installs SQL macros implementing the UTF-8 MurmurHash64A behavior of DuckDB 1.1.3, including empty strings and NULL. Golden values and randomized Unicode tests guard it. Do not replace it with built-in `HASH` or a different digest without an explicit simulation-contract change.
- `stable_decimal` preserves 1.1.3's nearest-even rounding of scaled FLOAT/DOUBLE census values and escalation percentages. Exact DECIMAL and string inputs retain their existing cast semantics. For example, a DOUBLE census amount of `100.005` stays `100.00`, while an exact DECIMAL input of the same amount becomes `100.01`.

Hash algorithm attribution and the MIT notice are in [the third-party notice](../third_party/duckdb_hash_license.txt). The authoritative upstream implementation is [DuckDB v1.1.3 hash.cpp](https://github.com/duckdb/duckdb/blob/v1.1.3/src/common/types/hash.cpp); the version-dependent built-in contract is documented in [DuckDB utility functions](https://duckdb.org/docs/stable/sql/functions/utility.html#hashvalue).

The SQL helpers bind intermediate values through single-element list transforms
to avoid repeated evaluation when DuckDB expands nested macros. Keep these bindings
when editing the helpers: removing them can materially increase simulation time.
This optimization preserves the same UTF-8 bytes, arithmetic, and NULL hash; it
does not adopt the current engine's built-in hash. See the
[optimization evidence](../perf/deterministic-hash-optimization-results-2026-10-12.md)
for the exact-parity checks and repeated matched performance results.

## Validation evidence

The 1.1.3 to 1.5.5 upgrade was validated by comparing complete 2025–2027 runs on both versions in fresh databases: every state relation matched in both directions (DOUBLE within `1e-8` absolute and `1e-12` relative tolerance, DECIMAL exactly), with only runtime bookkeeping tables and timestamp/invocation columns excluded.

## Existing databases and rollback

The migration does not request a newer storage format. On copies of a 1.1.3 database, both read-only access and a simple write/checkpoint in 1.5.5 left the file readable by 1.1.3. Fresh 1.5.5 simulation output and the persisted hash macros were also readable/callable with 1.1.3. These checks correct the earlier assumption in issue #750 that opening any old database necessarily upgrades it irreversibly.

Keep a filesystem backup of workspace archives before changing engine versions. Treat compatibility as verified for the tested operations, not a guarantee for arbitrary newer DuckDB features or an explicitly newer storage format. To roll back a deployment, restore the previous code/environment and use the preserved pre-upgrade archive if the affected database cannot be opened by the older engine. Never validate migration behavior in `dbt/simulation.duckdb`.

## Calibration and incremental publication

DuckDB 1.5.5 can report `Attempting to modify table fct_yearly_events but another
transaction has altered this table` even with one dbt thread and one connection.
An existing event column changing type triggers dbt's add/update/drop/rename
schema migration, which conflicts with row changes in the same transaction.

Event publication uses the `replace_simulation_year` strategy: synchronize the schema
with native `ALTER COLUMN TYPE`, then delete and insert only the requested
scenario/year in the same transaction. Empty replacements clear that partition;
failed replacements roll back both schema and row changes. All incremental models
use native type changes. Models that previously deleted a year in a pre-hook now
use `replace_simulation_year`, so deletion follows schema synchronization. The
default scope is scenario/year; the two eligibility models without scenario
columns explicitly retain their existing year-only scope and synchronize all
columns, so copied databases cannot silently retain stale types. The strategy
requires `simulation_year` and ignores `unique_key`; its partition predicate
replaces every row in scope. Keyed incremental models without pre-hook deletion
keep their existing replacement strategy.

This also covers `int_workforce_state_accumulator`, which can raise the same
commit error when calibrating a copied run with different column types. No archive
deletion or manual census repair is required. Deploy the updated dbt models and macros and restart the
backend; retry calibration to create a new disposable copy of its source run.

Regression tests use the production event model and incremental model configurations
in temporary dbt projects; the calibration transferability test exercises the full SQL:

```bash
pytest tests/integration/test_event_publication_schema_changes.py -v
pytest tests/integration/test_incremental_schema_changes.py -v
```

## Repeat the regression checks

```bash
source .venv/bin/activate
DBT_PARTIAL_PARSE=false DATABASE_PATH=/tmp/planalign-upgrade-test.duckdb \
  pytest tests/unit/test_stable_duckdb_semantics.py \
    tests/integration/test_multi_year_invariants.py \
    tests/integration/test_edge_config_matrix.py -v

# Always use a new output path and an explicit, identical config for each side.
DBT_PARTIAL_PARSE=false DATABASE_PATH=/tmp/planalign-upgrade-run.duckdb \
  planalign simulate 2025-2027 --config /tmp/upgrade-config.yaml \
    --database /tmp/planalign-upgrade-run.duckdb
```

Run the full CI workflow on the final PR head before merging an engine upgrade. Unit tests and dbt compilation alone do not exercise the year-two transaction boundary.
