# Installation

How to set up PlanAlign on a workstation for development or local use. To run it
on a shared server, see [deployment.md](deployment.md).

## Prerequisites

- **Python 3.12** (the version CI tests against)
- **Node.js 20.19+**, for the PlanAlign Studio frontend
- **[uv](https://docs.astral.sh/uv/)** (recommended) or pip
- Git
- An employee census file to simulate against

## 1. Install the Python packages

**macOS/Linux (uv, recommended):**

```bash
git clone <repository-url> planalign
cd planalign

uv venv .venv --python 3.12
source .venv/bin/activate
uv pip install -e ".[dev]"
```

**macOS/Linux (pip):**

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e ".[dev]"
```

**Windows (PowerShell):**

```powershell
winget install --id Python.Python.3.12 -e   # then restart the terminal
git clone <repository-url> planalign
cd planalign
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install --upgrade pip
pip install -e ".[dev]"
```

## 2. Install dbt packages and Studio dependencies

```bash
(cd dbt && dbt deps)
(cd planalign_studio && npm ci)
```

Studio uses npm because its lockfile is `planalign_studio/package-lock.json`.

## 3. Configure

### dbt profile

The orchestrator pins dbt to the repository's `dbt/profiles.yml`, which reads the
`DATABASE_PATH` environment variable. You only need a user profile if you run dbt
by hand against your own database. In that case, create `~/.dbt/profiles.yml`
(Windows: `%USERPROFILE%\.dbt\profiles.yml`):

```yaml
planalign_engine:
  target: dev
  outputs:
    dev:
      type: duckdb
      path: "{{ env_var('DATABASE_PATH') }}"
      threads: 1
```

The profile name must match `profile` in `dbt/dbt_project.yml`. This example
requires an explicit `DATABASE_PATH`, so every dbt command uses the database you
chose. The repository's own `dbt/profiles.yml` also honors `DATABASE_PATH`, but
falls back to the shared dev database `dbt/simulation.duckdb` when it is unset.

### Simulation parameters

Defaults live in `config/simulation_config.yaml`. The main settings:

```yaml
simulation:
  start_year: 2025
  end_year: 2029
  random_seed: 42
  target_growth_rate: 0.03

workforce:
  total_termination_rate: 0.12
  new_hire_termination_rate: 0.25
```

Studio users normally change these per workspace or scenario in the UI rather
than in this file.

## 4. Verify

```bash
planalign --version
planalign health          # system readiness; also detects DuckDB locks
planalign validate        # configuration validation
```

To check a hand-run dbt connection, run this from `dbt/` with a fresh database
path whose parent directory exists:

```bash
DATABASE_PATH=/absolute/path/to/setup-check.duckdb \
  dbt debug --profiles-dir "$HOME/.dbt"
```

In a virtualenv or conda environment, the first `import planalign_orchestrator`
(which `planalign health` does) installs a small `.pth` fix for sqlparse's token
limit. Outside one, nothing is installed on import and a warning is logged; run
`python scripts/install_sqlparse_fix.py` to install it. Don't patch sqlparse by
hand.

## 5. Start Studio

```bash
planalign studio
```

This starts the API on http://localhost:8000 (interactive docs at `/api/docs` when opened from the same machine without a token, or with `PLANALIGN_API_DOCS_ENABLED=true`)
and the frontend on http://localhost:5173, then opens a browser. Both bind to
`127.0.0.1` by default. See [runbook.md](runbook.md) for other start options.

This is development mode: the API reloads when code changes and the Vite
development server serves Studio. To serve Studio to other machines, build it
and use production mode, which serves Studio from the API's port:

```bash
(cd planalign_studio && npm ci && npm run build)   # writes planalign_studio/dist
planalign studio --production                     # Studio on http://localhost:8000
```

Rebuild after every upgrade (stop Studio first); production mode warns when
Studio sources are newer than the build.

## Next steps

- [development.md](development.md): tests, the dbt workflow, and the
  isolated-database rule for validating changes
- [architecture.md](architecture.md): how the pieces fit together
- [runbook.md](runbook.md): operating and troubleshooting a running install
