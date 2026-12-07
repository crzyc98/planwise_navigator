# Architecture

## System overview

```mermaid
flowchart LR
    user([Analyst in a browser])
    cli([Developer / scheduled job])

    subgraph host["PlanAlign host (on-premises)"]
        studio["Studio frontend<br/>React + Vite<br/>:5173"]
        api["Studio API<br/>FastAPI + WebSocket<br/>:8000"]
        clicmd["planalign CLI"]
        orch["Orchestrator<br/>planalign_orchestrator"]
        dbt["dbt project<br/>dbt/"]
        ws[("Workspaces<br/>workspaces/&lt;ws&gt;/scenarios/&lt;sc&gt;/runs/&lt;run&gt;/<br/>one DuckDB per run")]
        var[("var/<br/>batch, ensemble, optimizer<br/>and report outputs")]
        census[("data/<br/>census inputs")]
    end

    user -->|HTTP| studio
    studio -->|REST + live telemetry| api
    cli --> clicmd
    api --> orch
    clicmd --> orch
    orch -->|runs dbt per year, threads 1| dbt
    dbt -->|reads and writes| ws
    dbt -->|reads and writes| var
    census --> orch
```

Nothing leaves the host. Teams share a workspace by exporting it from Studio
as an archive and importing it elsewhere (see [SECURITY.md](../SECURITY.md)).

## Per-year data flow

```mermaid
flowchart TB
    census[Census + config seeds] --> stg["Staging<br/>stg_*"]
    stg --> found["FOUNDATION<br/>baseline workforce, compensation"]
    prev[("Year N-1 state<br/>accumulators, snapshot")] --> found
    found --> gen["EVENT_GENERATION<br/>hire, termination, promotion,<br/>merit, enrollment events"]
    gen --> events[("fct_yearly_events<br/>immutable event store")]
    events --> acc["STATE_ACCUMULATION<br/>accumulators, contributions, match"]
    acc --> snap[("fct_workforce_snapshot<br/>Dec 31 state")]
    snap --> val["VALIDATION<br/>dbt data-quality tests"]
    val --> rep["REPORTING<br/>Studio views, exports"]
    snap -.->|feeds year N+1| prev
```

## Package layout

```
planalign_core/          Shared domain package: event payloads (Pydantic v2),
                         simulation config schema, constants, network config
planalign_orchestrator/  Simulation engine: pipeline stages, dbt runner,
                         event generators, validation, error handling
planalign_cli/           Rich/Typer terminal interface (planalign command)
planalign_api/           FastAPI backend for Studio (REST + WebSocket)
planalign_studio/        React/Vite + Tailwind v4 frontend
dbt/                     dbt project: staging → intermediate → marts
config/                  YAML configuration only (simulation_config.yaml)
var/                     Runtime outputs (git-ignored): artifacts, reports,
                         logs, outputs, backups
workspaces/              Studio workspace storage (planalign_api settings)
```

Dependency direction: `planalign_cli` and `planalign_api` sit on top of
`planalign_orchestrator`, which (like everything else) imports domain types from
`planalign_core`. Nothing imports from the CLI or API layers.

## Event sourcing

The system of record is `fct_yearly_events`: an append-only table of UUID-stamped,
typed events. Workforce state (`fct_workforce_snapshot`) is a point-in-time
projection derived from events, never edited in place.

Principles:

- **Immutability** — events are written once per (scenario, plan design, year).
- **Reproducibility** — same config + random seed ⇒ byte-identical event stream.
- **Type safety** — every payload is a Pydantic v2 model in `planalign_core.events`
  (see [data-model.md](data-model.md)).

New event types implement the `EventGenerator` ABC in
`planalign_orchestrator/generators/` and register via
`@EventRegistry.register("name")`; `generators/sabbatical.py` is the minimal example.

## Pipeline

`PipelineOrchestrator.execute_multi_year_simulation(start_year, end_year)` runs each
year through the stages defined in `planalign_orchestrator/pipeline/workflow.py`:

1. **INITIALIZATION** — load seeds and staging data
2. **FOUNDATION** — baseline workforce and compensation
3. **EVENT_GENERATION** — hire / termination / promotion / merit / enrollment
   events; ends by publishing `fct_yearly_events`
4. **STATE_ACCUMULATION** — accumulators, then contributions and match, then
   `fct_workforce_snapshot`
5. **VALIDATION** — data-quality checks (dbt tests)
6. **REPORTING** — audit reports and run summaries

Pipeline modules (`planalign_orchestrator/pipeline/`): `workflow.py` (stage
definitions), `state_manager.py`, `year_executor.py`,
`event_generation_executor.py`, `hooks.py`, `data_cleanup.py`.

## dbt layers

Models live under `dbt/models/` in three tiers, built with `--threads 1`:

| Tier | Prefix | Role |
|------|--------|------|
| Staging | `stg_*` | Clean raw/seed data |
| Intermediate | `int_*` | Business logic, event generation, accumulators |
| Marts | `fct_*`, `dim_*` | Final outputs |

Heavy models filter by `{{ var('simulation_year') }}` and use incremental
materialization. Many incremental models, including `fct_yearly_events`, use the
custom `replace_simulation_year` strategy
(`dbt/macros/utils/incremental_year_replace.sql`), which deletes and reinserts the
simulated year's rows in one transaction. Older models, including
`fct_workforce_snapshot`, still use `delete+insert`.

**Circular-dependency rule:** `int_*` models must not read `fct_*` tables, with two
sanctioned exceptions — `fct_yearly_events` (published during EVENT_GENERATION,
and therefore available to STATE_ACCUMULATION consumers) and
prior-year reads of `fct_workforce_snapshot`.

## Temporal state accumulators

Cross-year state (enrollment, deferral rates) uses the accumulator pattern: Year N
reads Year N−1 rows from `{{ this }}` plus Year N events, producing state without
circular refs. Examples: `int_enrollment_state_accumulator`,
`int_deferral_rate_state_accumulator`.

Build order within a year:
`int_*` events → `fct_yearly_events` → accumulators → `fct_workforce_snapshot`.

## Error handling

`planalign_orchestrator/exceptions.py` defines a `NavigatorError` hierarchy
(`DatabaseError`, `ConfigurationError`, `PipelineError`, `DbtError`,
`ResourceError`, `StateError`) carrying execution context (stage, model,
correlation ID) and resolution hints; `error_catalog.py` pattern-matches known
failures.

## Databases

- `dbt/simulation.duckdb` — shared dev database; fine for reads, never for
  validating changes.
- One isolated `.duckdb` per scenario for batch runs and Studio simulations.
- `get_database_path()` (from `planalign_orchestrator.config`) resolves the active
  database and honors the `DATABASE_PATH` environment variable.
