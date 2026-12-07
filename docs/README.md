# PlanAlign Engine — Documentation

Documentation for the PlanAlign workforce-simulation platform. Removed documents
remain in git history. Day-to-day agent/developer guidance lives in the repo-root
[CLAUDE.md](../CLAUDE.md).

## Start here

| Document | What it is for |
|----------|----------------|
| [overview.md](overview.md) | What the platform does, for whom, and the technology stack |
| [installation.md](installation.md) | Prerequisites, setup and configuration on a workstation |
| [development.md](development.md) | Testing, the dbt workflow and the isolated-database rule |
| [runbook.md](runbook.md) | Operating, troubleshooting, backups and upgrades |
| [deployment.md](deployment.md) | Running on a shared server (draft) |

## Guides for Studio users

| Document | What it is for |
|----------|----------------|
| [guides/analyst_configuration.md](guides/analyst_configuration.md) | Configuring a projection in Studio, step by step |
| [guides/census_file_format.md](guides/census_file_format.md) | The census columns and value formats the importer accepts |
| [guides/new_hire_enrollment_rates.md](guides/new_hire_enrollment_rates.md) | Controlling who enrolls among new hires, and at what rate |
| [guides/growth_metrics.md](guides/growth_metrics.md) | What each pay growth figure in Studio measures |
| [guides/scenario_comparison.md](guides/scenario_comparison.md) | Comparing scenarios: comparison data and errors, Winners & Losers, exports |
| [guides/net_employer_cost.md](guides/net_employer_cost.md) | Gross cost, forfeiture offset and net employer cost |
| [guides/compliance_reporting.md](guides/compliance_reporting.md) | The Compliance Overview, its metrics, and the 401(a)(4) reporting contract |
| [guides/run_provenance_report.md](guides/run_provenance_report.md) | The read-only audit report for an archived run |
| [guides/error_troubleshooting.md](guides/error_troubleshooting.md) | Causes and fixes for calibration, rerun, initialization and config-drift errors |

## Guides for engine and CLI work

| Document | What it is for |
|----------|----------------|
| [guides/parameter_fitting.md](guides/parameter_fitting.md) | Fitting parameters from census history (`planalign fit`) |
| [guides/backtesting.md](guides/backtesting.md) | Backtesting fitted parameter packs against held-out years |
| [guides/seed_ensembles.md](guides/seed_ensembles.md) | Running a scenario over many seeds, in Studio or the CLI |
| [guides/plan_design_optimizer.md](guides/plan_design_optimizer.md) | Searching bounded plan levers against explicit objectives |
| [guides/parallel_scenario_fanout.md](guides/parallel_scenario_fanout.md) | Running scenarios in parallel, one database each |
| [guides/contribution_sources.md](guides/contribution_sources.md) | Pre-tax/Roth source allocation and the mandatory Roth model |
| [guides/configuration_field_inventory.md](guides/configuration_field_inventory.md) | How each Studio configuration field maps to engine inputs |
| [guides/dbt_terminal_outputs.md](guides/dbt_terminal_outputs.md) | Why each scheduled terminal dbt model is kept |
| [guides/duckdb_upgrade.md](guides/duckdb_upgrade.md) | The DuckDB compatibility contract for engine upgrades |
| [guides/employer_eligibility_characterization.md](guides/employer_eligibility_characterization.md) | Reconciliation of the employer eligibility characterization totals (#840) |
| [guides/ci_measurements.md](guides/ci_measurements.md) | CI policy, coverage inventory and test-shard timings |

## Performance records

| Document | What it is for |
|----------|----------------|
| [perf/run_cost_profile.md](perf/run_cost_profile.md) | Generated run-cost profile: dbt overhead against DuckDB compute |
| [perf/run_cost_profile_production.md](perf/run_cost_profile_production.md) | The production-path run-cost baseline |
| [perf/orchestrator_python_residue.md](perf/orchestrator_python_residue.md) | What the orchestrator-Python residue spends time on (#521) |
| [perf/state-pipeline-redesign.md](perf/state-pipeline-redesign.md) | The state pipeline redesign (Feature 122) and its results |
| [perf/deterministic-hash-optimization-results-2026-10-12.md](perf/deterministic-hash-optimization-results-2026-10-12.md) | The native-kernel decision and the hash optimization's evidence |
| [perf/optimizer_screening.md](perf/optimizer_screening.md) | First-year optimizer screening feasibility (#836) |

## Studies

| Document | What it is for |
|----------|----------------|
| [studies/pay_growth_results.md](studies/pay_growth_results.md) | Pay growth study design, results and 25k addendum (#1111, #1112) |
| [studies/calibration_gate_design.md](studies/calibration_gate_design.md) | Frozen design for the calibration default gate (#1093) |
| [studies/acquisition_minimum_wage_validation.md](studies/acquisition_minimum_wage_validation.md) | Validation of the acquisition and minimum wage features (#1232) |

## Reference

| Document | What it is for |
|----------|----------------|
| [architecture.md](architecture.md) | System diagrams, packages, pipeline stages, event sourcing, dbt layers |
| [data-model.md](data-model.md) | Event types, payloads, and the key DuckDB tables |
| [plan_design_assignment.md](plan_design_assignment.md) | Assigning employees to plan designs, and per-design benefits |
| [VERSIONING_GUIDE.md](VERSIONING_GUIDE.md) | Version numbers and the automatic release process |
| [examples/backtest_reference/](examples/backtest_reference/) | A reference backtest scorecard (Markdown and JSON) |
| [third_party/duckdb_hash_license.txt](third_party/duckdb_hash_license.txt) | Attribution and licence for the hash algorithm |
