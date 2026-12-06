# Deployment

> **Draft.** This is a starting point. Sections marked `TODO` need details about
> our environment that aren't in this repository. Replace them before relying
> on this guide.

How PlanAlign is deployed to a shared server. For a workstation install, see
[installation.md](installation.md). For operating a running server, see
[runbook.md](runbook.md).

## Overview

PlanAlign runs entirely on-premises. One host runs:

- the **Studio API** (FastAPI, default port `8000`), which also serves the
  built Studio frontend in production mode
- simulations, which the API starts on the same host and which write one
  DuckDB file per run under the workspaces directory

There is no external database or message queue, and nothing is sent off the
host. See the
[architecture diagram](architecture.md#system-overview).

TODO: describe our topology. For example: hostnames, which environments exist
(dev / UAT / prod), and whether users reach Studio directly or through a
reverse proxy.

## Server requirements

| Resource | Guidance |
|----------|----------|
| OS | Linux (TODO: distribution and version) |
| Python | 3.12 |
| Node.js | 20.19+ |
| Memory | Under 8 GB peak per simulation. Size for the number of simulations allowed to run at once. |
| Disk | About 1 GB per 50,000 employees per simulated year, times the runs kept per scenario. Studio keeps 3 runs per scenario by default. |
| CPU | dbt runs single-threaded, so clock speed matters more than core count. |

TODO: our actual server size.

### Census upload limits

Census files have a 500-column limit. A mapped import (Data Import) may be up
to 500 MiB and 2,000,000 rows, and a direct census upload up to 50 MiB. A
file at the mapped-import limits legitimately needs several GB of memory to
parse, so size the server for the largest census you expect.

The CSV width checks stop cheap extreme files early. They don't bound
parser memory for every file:

- **Mapped import (Data Import).** Before pandas parses a CSV, the API reads
  its first 1 MiB and checks the first 50 records. It rejects a record with
  more than 500 columns, a header or first data row that doesn't end in that
  first 1 MiB, and a value past the header's last column. After parsing, the
  500-column limit is checked again.
- **Direct census upload.** Before the table is built, DuckDB's own CSV
  sniffer reports the column count (with a 256 MB memory cap), and a Parquet
  file's column count comes from its schema. The 500-column limit is checked
  again once the table exists, before anything is written.
- A very long row deeper in a CSV is bounded only by the upload size limit.

## Service account and file layout

- Run PlanAlign under a dedicated low-privilege account. TODO: account name.
- TODO: install path for the code, for example `/opt/planalign`.
- TODO: data paths. Set `PLANALIGN_API_WORKSPACES_ROOT` if workspaces should
  live outside the checkout, for example on a separate volume.
- Files PlanAlign creates are readable only by the service account (umask
  `077`). Set `PLANALIGN_UMASK` only if a group needs access.

## Configuration

Settings come from environment variables, or a `.env` file in the API's working
directory. Keep secrets out of the repository and out of any `VITE_*` variable,
because those are compiled into the public frontend bundle.

| Variable | Production value |
|----------|------------------|
| `PLANALIGN_API_HOST` | TODO: the address to bind. The default is `127.0.0.1`. |
| `PLANALIGN_API_TOKEN` | Required beyond loopback. At least 16 characters, at least 5 different characters and no repeated pattern; generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. TODO: where the secret is stored. |
| `PLANALIGN_API_CORS_ORIGINS` | The HTTPS address users open Studio at, for example `https://studio.example.com`, and nothing else. Never `*`. The default still lists the development server's `http://localhost:5173` and `http://127.0.0.1:5173`, so set it explicitly in production. |
| `PLANALIGN_API_ALLOWED_HOSTS` | TODO: the DNS names the API is reached by. |
| `PLANALIGN_API_COOKIE_SECURE` | `true` when users reach Studio over HTTPS (required with more than one proxy in front). |
| `PLANALIGN_API_TRUSTED_PROXIES` | The reverse proxy's IP, if it is not on loopback. Never a range that includes clients. |
| `PLANALIGN_STUDIO_ALLOWED_HOSTS` | Development mode only: the DNS names the Vite dev server is reached by. |
| `PLANALIGN_API_STUDIO_DIR` | Optional. A built Studio `dist` folder to serve in production mode; the default is `planalign_studio/dist`. A folder containing `package.json` or `node_modules` (the source folder) is refused. Other modes never serve it. |
| `PLANALIGN_API_WORKSPACES_ROOT` | TODO, if not the default `workspaces/`. |
| `PLANALIGN_API_STORAGE_LIMIT_GB` | TODO. The default is `10`. Health warns above 90%. |
| `PLANALIGN_API_MAX_CONCURRENT_SIMULATIONS` | `1` unless the server has the memory for more. |
| `PLANALIGN_API_MAX_CONCURRENT_BULK_EXPORTS` | Bulk workspace exports that may run at once. The default is `2`; another request gets `429` until one finishes. |
| `PLANALIGN_API_BULK_EXPORT_MAX_RETAINED_BYTES` | Total size of finished bulk export archives kept for download. The default is `10737418240` (10 GiB). Older exports are removed first; the newest is always kept. |
| `PLANALIGN_API_CENSUS_ROLLFORWARD_JOB_TTL_SECONDS`, `PLANALIGN_API_CENSUS_ROLLFORWARD_JOB_MAX_ENTRIES` | Leave unset. How long (default `3600` seconds) and how many (default `100`) finished census roll-forward jobs the API remembers. |
| `PLANALIGN_API_OPTIMIZER_MAX_RUNS` | The most runs one optimizer search may ask for. The default is `200`; the highest allowed is `10000`. Each run is a full simulation. |
| `PLANALIGN_API_DOCS_ENABLED` | Leave unset. `true` serves `/api/docs`, `/api/redoc` and `/api/openapi.json` (still behind the token); they are otherwise served only to requests from the same machine when no token is set. |
| `PLANALIGN_API_ALLOW_PROJECT_DB_FALLBACK` | Leave unset. |

Follow the hardening checklist in [SECURITY.md](../SECURITY.md#hardening-checklist-for-non-local-deployments).

## Serving the frontend

Build Studio on the server after each install or upgrade, then run production
mode:

```bash
(cd planalign_studio && npm ci && npm run build)   # writes planalign_studio/dist
planalign studio --production --no-browser
```

Production mode runs one API process without auto-reload and no Vite or npm
process. The API serves the build at `/` on its own port, answers client-side
routes with `index.html`, and keeps `/api/*` and `/ws/*` for the API. Studio
calls the API and WebSockets on the address it was loaded from, so one build
works under any host name; don't set `VITE_API_URL` or `VITE_WS_URL` when
building. The command refuses to start when there is no build, and warns
(without stopping) when some Studio source file is newer than the build; the
check compares file times, so treat it as a hint. To serve a build kept
elsewhere, for example one shipped without the sources, set
`PLANALIGN_API_STUDIO_DIR` to that `dist` folder (no age check then).

Stop the service before rebuilding. While `index.html` is missing during a
rebuild, Studio pages answer `503`.

In production mode the API's log output goes to the command's stdout and
stderr (development mode shows it only with `--verbose`). With `--host
0.0.0.0`, the command opens `http://localhost:<port>` (or the first allowed
host, if `localhost` is not allowed) unless the machine's address is in
`PLANALIGN_API_ALLOWED_HOSTS`, and says which address to add.

Because Studio and the API share one origin, Studio's own address needs no
`PLANALIGN_API_CORS_ORIGINS` entry when users reach the API directly over
HTTP. Behind a TLS proxy the API sees plain HTTP, so list the `https://` address
users open in `PLANALIGN_API_CORS_ORIGINS` and set
`PLANALIGN_API_COOKIE_SECURE=true`. When a request is known to be HTTPS (that
setting, or `X-Forwarded-Proto: https` from a trusted proxy), the API does not
accept the plain `http://` form of its own address as an origin.

Hashed files under `/assets/` are cached for a year; `index.html` and other
files are revalidated on every load by an ETag of their content (`304` when
unchanged). Studio pages carry
`Content-Security-Policy: default-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'`.
Live progress uses same-origin WebSockets, which `'self'` allows in current
browsers; Safari before 15.4 does not, so use a current browser.

Development mode (`planalign studio` without `--production`) still works on a
server but prints a note when it binds beyond loopback, naming the
development servers it started (API auto-reload, the Vite development server).

## TLS and reverse proxy

The API serves plain HTTP. Put a reverse proxy (TODO: nginx, Caddy, or the
corporate load balancer) in front to terminate TLS. The proxy must:

- forward all paths to the API (Studio, `/api/*`, and the WebSocket paths
  `/ws/*` with WebSocket upgrade enabled)
- pass the original `Host` header, which must appear in
  `PLANALIGN_API_ALLOWED_HOSTS`
- keep the browser's `Origin` header; the address users open Studio at must
  appear in `PLANALIGN_API_CORS_ORIGINS`

The API starts uvicorn with proxy headers off, so `X-Forwarded-For` and
`X-Forwarded-Proto` are not applied by uvicorn. Set
`PLANALIGN_API_COOKIE_SECURE=true` behind HTTPS. Wrong tokens are limited per
client. The API reads the client from `X-Forwarded-For` only past loopback and
`PLANALIGN_API_TRUSTED_PROXIES`, so the proxy must set `X-Forwarded-For` to the
client's address, and, if it is not on loopback, its own address must be listed
there. List proxy addresses only, never a range that also holds clients. Without
a usable forwarded address the API cannot tell clients apart and does not
limit them.

The Vite development server that `planalign studio` runs in development mode is not throttled. Its
proxy removes client-supplied forwarding headers and adds none, so the API sees
every browser behind it as one client and does not limit any of them; it also
does not serve the API docs. Wrong-token throttling needs clients to reach the
API directly or through a proxy described above.

TODO: proxy config, certificate source and renewal.

## Authentication

Studio uses one shared token (`PLANALIGN_API_TOKEN`). Users enter it once per
browser session.

TODO: if single sign-on is required, describe the plan. The API has no SSO
support today, so SSO would sit in the reverse proxy in front of the token.

## Process management

TODO: how the service is started and kept running (systemd, supervisor, or
another tool), with the unit file. The API logs to stdout, so the process
manager should capture it.

```ini
# Example systemd unit. Adjust paths, user and environment before use.
[Unit]
Description=PlanAlign Studio
After=network.target

[Service]
User=TODO
WorkingDirectory=TODO
EnvironmentFile=TODO
ExecStart=TODO/.venv/bin/planalign studio --production --no-browser
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Release process

TODO: how a release reaches the server (for example a CI/CD job, or a manual
checkout of a release tag). Releases are tagged automatically when the
`chore(release)` PR merges (see [VERSIONING_GUIDE.md](VERSIONING_GUIDE.md)).

The manual steps are in the runbook under
[Upgrades and rollback](runbook.md#upgrades-and-rollback).

## Firewall and network

- TODO: which client networks may reach the Studio ports.
- Outbound access is only needed for installing packages during deployment.

## Backups and monitoring

- Backups: see [runbook.md](runbook.md#backups). TODO: schedule, destination,
  retention and who checks restores.
- Monitoring: poll `GET /api/health`. TODO: which monitoring tool and who gets
  alerted.

## Deployment checklist

- [ ] Server provisioned with Python 3.12 and Node.js 20.19+
- [ ] Service account created
- [ ] Code installed at a release tag ([installation.md](installation.md) steps 1–2)
- [ ] Environment variables set, token stored in the secret store
- [ ] Studio built (`npm ci && npm run build` in `planalign_studio/`)
- [ ] Reverse proxy with TLS configured
- [ ] Service starts on boot and restarts on failure
- [ ] `GET /api/health` returns `healthy: true` through the proxy
- [ ] A test simulation completes in Studio
- [ ] Backups scheduled and one restore tested
- [ ] Monitoring alert configured
