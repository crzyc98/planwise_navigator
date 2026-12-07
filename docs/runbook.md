# Runbook

Day-to-day operation of a running PlanAlign install: starting and stopping it,
checking health, and fixing the problems that come up most often. For
first-time setup see [installation.md](installation.md). For how the server is
provisioned, see [deployment.md](deployment.md).

## At a glance

| Item | Value |
|------|-------|
| Studio frontend | port `5173` (development mode), or the API port with `--production` |
| Studio API | port `8000`, docs at `/api/docs` (loopback without a token, or `PLANALIGN_API_DOCS_ENABLED=true`) |
| Liveness check | `GET /api/health` (no token needed) |
| Detailed status | `GET /api/system/status` (needs the token when one is set) |
| CLI health check | `planalign health` |
| Studio data | `workspaces/` (override with `PLANALIGN_API_WORKSPACES_ROOT`) |
| Run outputs | `workspaces/<workspace>/scenarios/<scenario>/runs/<run_id>/` |
| Batch, ensemble and report outputs | `var/` |
| Census inputs | `data/` |
| Logs | see [Logs](#logs) |

`data/`, `var/`, `workspaces/` and every `*.duckdb` file hold census-derived
data. Treat them as confidential, and don't paste their contents into tickets
or chat.

## Start, stop, restart

```bash
planalign studio                          # API + frontend, opens a browser
planalign studio --no-browser             # on a server
planalign studio --api-only               # API only
planalign studio --frontend-only          # frontend only
planalign studio --api-port 8001 --frontend-port 3000
planalign studio --host <address>         # bind beyond loopback (set a token first)
planalign studio --production --no-browser  # server: built Studio on the API port, no reload
```

Production mode needs a build: `(cd planalign_studio && npm ci && npm run build)`.
It serves `planalign_studio/dist`, or the `dist` folder in
`PLANALIGN_API_STUDIO_DIR`, and writes the API's logs to its own output. Stop
it before rebuilding.

Stop it with `Ctrl+C` in its terminal, or through the process manager on a
server (see [deployment.md](deployment.md)).

Before a restart, check Studio for running simulations. Restarting the API
stops any run in progress. On startup the API marks those runs failed, and
they must be started again from Studio. A restart also signs every Studio user
out, because sessions are held in memory.

## Health checks

```bash
curl -s http://127.0.0.1:8000/api/health
planalign health
planalign status --detailed
```

`/api/health` returns `healthy: false` with `issues` when it can't create or
reach the workspaces directory. It returns `warnings` when the default config is
missing or workspace storage is above 90% of `PLANALIGN_API_STORAGE_LIMIT_GB`
(default 10 GB).

`planalign health` also reports a DuckDB file that another process has locked.

## Logs

| Source | Location |
|--------|----------|
| API server | stdout/stderr (the journal or log file when run under a process manager) |
| One Studio simulation | `runs/<run_id>/simulation.log` in the scenario folder |
| Calibration jobs | `worker.log` in the job's folder |
| Ensemble and parameter-fit jobs | `job.log` in the job's folder |
| Orchestrator (CLI runs) | `var/logs/navigator.log` (JSON, rotates at 10 MB, keeps 10) |
| dbt | `dbt/logs/dbt.log` |

Add `--verbose` to `planalign studio` or any CLI command for more detail.

## Common problems

### "Conflicting lock is held" or "database is locked"

Another process has the DuckDB file open, usually an IDE, DBeaver, or a
notebook. Run `planalign health` to see which file is locked, close the other
program, and start the run again.

### Disk is filling up

Old Studio runs and aged `var/` artifacts accumulate.

```bash
planalign gc                 # dry run: lists what it would delete
planalign gc --yes           # delete
planalign gc --older-than-days 7 --yes
```

Studio keeps the last `storage.max_runs_per_scenario` runs per scenario
(default 3) and prunes older ones itself. `gc` cleans up what that pruning
misses, plus `var/` artifacts older than `storage.artifact_max_age_days`
(default 14).

### A simulation failed

1. Open the run's `simulation.log` and find the first error. Later errors are
   usually knock-on failures.
2. The error message often includes a resolution hint from the error catalog.
   Follow it first.
3. Check the scenario's config with `planalign validate`.
4. If the failure is in a dbt model, the model name is in the log. Check
   `dbt/logs/dbt.log` for the SQL error.

### Results look wrong after calibrating

If you clicked Apply in calibration and then Match Census, Match Census may
have replaced the calibrated ranges. Check the run's `config.yaml` in its run
folder to see the values the run actually used.

### Event counts differ between two runs

Event counts depend mostly on configuration. Two runs only compare if they used
the same config and seed. Each run's metadata stamps its config fingerprint and
seed. Compare those before treating a difference as a bug.

### Studio loads but API calls fail

| Symptom | Cause and fix |
|---------|---------------|
| HTTP `400` on every request | The `Host` header isn't allowed. Add the DNS name to `PLANALIGN_API_ALLOWED_HOSTS` (and `PLANALIGN_STUDIO_ALLOWED_HOSTS` for the frontend). |
| HTTP `401` | A token is set. Sign in again in Studio, or send `Authorization: Bearer <token>` from scripts. Sessions last `PLANALIGN_API_SESSION_TTL_HOURS` (default 12). |
| HTTP `429` | The simulation queue is full. Wait for runs to finish. Raise `PLANALIGN_API_MAX_CONCURRENT_SIMULATIONS` only if the server has the memory for it. From bulk export, `429` means `PLANALIGN_API_MAX_CONCURRENT_BULK_EXPORTS` exports are already running; wait for one to finish. On sign-in or with a token header, `429` means 10 wrong tokens came from that client within 5 minutes; wait the `Retry-After` seconds (60). |
| Live progress never updates | The WebSocket closed with code `1008`. The browser's origin must be listed in `PLANALIGN_API_CORS_ORIGINS`. Code `4401` means the session signed out or expired; sign in again. |
| `/api/docs` returns `404` | Without a token, docs are served only to a browser on the same machine. With a token, or from elsewhere, set `PLANALIGN_API_DOCS_ENABLED=true` to serve them behind the token. |
| API won't start: token error | `PLANALIGN_API_TOKEN` is shorter than 16 characters, has fewer than 5 different characters, or is one block repeated. Generate a new one, or unset it on a loopback-only install. |
| API won't start: CORS error | `PLANALIGN_API_CORS_ORIGINS` contains `*`. List the origins explicitly. |
| Saving or running returns 403 "not an allowed origin" | The address Studio is open at is not in `PLANALIGN_API_CORS_ORIGINS`. Add it (comma-separated), or add the host to `PLANALIGN_STUDIO_ALLOWED_HOSTS` before `planalign studio`. Studio's dev server runs on port `5173` by default. |
| `--production` exits: no Studio build | Run `(cd planalign_studio && npm ci && npm run build)`, then start again. |
| `--production` exits: "is a Studio source folder" | `PLANALIGN_API_STUDIO_DIR` points at `planalign_studio/`. Point it at the built `dist` folder, or unset it. |
| `--production` warns that sources are newer than the build | Rebuild if Studio changed since the last build. The check compares file times, so it can also appear after a checkout without any change. |
| `--production` prints "... is not in PLANALIGN_API_ALLOWED_HOSTS" | Studio is served by the API, so the address you open must be an allowed host. It opens `localhost` (or the first allowed host) instead; add the address to open it from other machines. |
| Studio pages return `503` | `index.html` is missing, usually during a rebuild. Stop the service before rebuilding, then start it again. |
| Port already in use | Another copy is running. Find it with `lsof -i :8000` and stop it, or start on other ports. |

### `ModuleNotFoundError`

The virtual environment isn't active, or the install is incomplete. Activate
`.venv` and run `uv pip install -e ".[dev]"` again.

### `Maximum number of tokens exceeded` from sqlparse

The `.pth` fix wasn't installed in this environment. In a virtualenv or conda
environment, run `planalign health` once, which imports the orchestrator and
installs it. Outside one, run `python scripts/install_sqlparse_fix.py`. Don't
patch sqlparse by hand.

### Files left by workspace sync

Workspace sync (`planalign sync`) was removed. If it was set up, the
workspaces folder still has a `.git/` folder, `.gitignore`,
`.planalign-sync.yaml` and `.planalign-sync-log.json`. PlanAlign doesn't read,
change or export them. When `.git/`, `.planalign-sync.yaml` or
`.planalign-sync-log.json` is there, the API logs a line about them at startup
(`.gitignore` alone doesn't, since it may be there for other reasons).

The `.git/` folder may hold commits that were never pushed, so check it with
Git and save any history you need. Its Git configuration may hold a remote
address that includes an access token: revoke or rotate that token, and remove
the folder once any unpushed history has been saved. To share a workspace, use
**Export** and **Import Workspace** in Studio's workspace manager.

`PLANALIGN_API_GIT_REMOTE_ALLOWED_SCHEMES`,
`PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS` and
`PLANALIGN_API_GIT_REMOTE_ALLOW_PRIVATE_NETWORKS` no longer do anything. If
`.env` or the environment still sets them, the API and CLI ignore them and log
a warning naming them; remove them to stop the warning.

## Backups

Back up these directories:

- `workspaces/`: all Studio workspaces, scenarios, configs and run databases
- `data/`: census inputs
- `config/`: if you changed the default configuration

Stop the API, or make sure no simulations are running, before copying the
DuckDB files, so a copy never catches a database mid-write. Backups contain
census data and need the same access controls as the originals.

## Upgrades and rollback

```bash
git fetch --tags
git checkout <release-tag>              # for example v3.6.0
uv pip install -e ".[dev]"
(cd dbt && dbt deps)
(cd planalign_studio && npm ci)
(cd planalign_studio && npm run build)  # production mode only
planalign health
```

Then restart Studio. Read the release's entry in [CHANGELOG.md](../CHANGELOG.md)
first for anything that changes results or settings.

To roll back, check out the previous tag and repeat the same steps. Runs stay
in their own databases, so a rollback doesn't change past results. A run made
on the newer version stays as it was.

## Security incidents

Report suspected vulnerabilities privately as described in
[SECURITY.md](../SECURITY.md), never in a public issue. If a token may have
leaked, change `PLANALIGN_API_TOKEN` and restart the API. That ends every
existing Studio session.

## Escalation

<!-- TODO: fill in who owns PlanAlign and how to reach them. -->

| Need | Contact |
|------|---------|
| Application owner | TODO |
| Server or infrastructure | TODO |
| Security | See [SECURITY.md](../SECURITY.md) |
