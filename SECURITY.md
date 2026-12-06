# Security Policy

PlanAlign Engine is an **on-premises** workforce and DC-plan simulation platform. It processes employee census data (PII and compensation data) and is designed to run entirely inside a controlled network with **zero cloud dependencies**.

## Supported Versions

| Version | Supported |
|---------|-----------|
| 3.8.x   | ✅ Active |
| 3.7.x   | ⚠️ Critical fixes only |
| 3.6.x   | ⚠️ Critical fixes only |
| 3.5.x   | ⚠️ Critical fixes only |
| 3.4.x   | ⚠️ Critical fixes only |
| 3.3.x   | ⚠️ Critical fixes only |
| 3.2.x   | ⚠️ Critical fixes only |
| 3.1.x   | ⚠️ Critical fixes only |
| 3.0.x   | ⚠️ Critical fixes only |
| 2.2.x   | ⚠️ Critical fixes only |
| 2.1.x   | ⚠️ Critical fixes only |
| < 2.1   | ❌ Unsupported |

## Reporting a Vulnerability

Do **not** open a public GitHub issue for security vulnerabilities.

- Report privately via **GitHub Security Advisories** ("Report a vulnerability" on the repository's Security tab), or contact the repository owner directly.
- Include: affected component (CLI / API / Studio / dbt models), reproduction steps, impact assessment, and the version or commit SHA.
- You should receive an acknowledgment within 5 business days. Please allow a reasonable disclosure window before sharing details publicly.

## Deployment Security Model

### Network defaults (PlanAlign API / Studio)

The FastAPI backend ships with safe-by-default network settings:

- **Loopback binding by default** — both the API and Studio frontend bind to loopback (`127.0.0.1`). Non-loopback binding is an explicit opt-in via `PLANALIGN_API_HOST` or `planalign studio --host`. The Vite development server accepts only an explicit Host allowlist; set `PLANALIGN_STUDIO_ALLOWED_HOSTS` to a comma-separated list when using DNS names.
- **Host header allowlist** — the API answers `400` to HTTP and WebSocket requests whose `Host` is not `localhost`, `127.0.0.1`, `::1`, or the configured bind host (when it is a specific address, not `0.0.0.0`/`::`). Set `PLANALIGN_API_ALLOWED_HOSTS` to a comma-separated list to replace the defaults, for example when serving the API under a DNS name; wildcards are not supported. Studio needs no extra setting: its Vite proxy sends the API's own address as `Host`.
- **Shared-token authentication** — set `PLANALIGN_API_TOKEN` to require authentication on API routes. The API docs (`/api/docs`, `/api/redoc`, `/api/openapi.json`) are served only when the API is configured for loopback without a token and the request itself comes from loopback with no non-loopback `X-Forwarded-For` hop, or when `PLANALIGN_API_DOCS_ENABLED=true`, in which case they require the token; otherwise they answer `404`, and the docs page's allowance for `cdn.jsdelivr.net` scripts is not in any response's Content-Security-Policy. Scripts and CLI callers pass `Authorization: Bearer <token>` or `X-API-Token`. Studio signs in on first load via `POST /api/auth/session`, which verifies the token in constant time and issues an `HttpOnly`, `SameSite=Strict`, `Path=/` session cookie (`planalign_session`, with TTL controlled by `PLANALIGN_API_SESSION_TTL_HOURS`, default 12 hours). State-changing cookie-authenticated requests and `POST`/`DELETE /api/auth/session` also require a single `Origin` that is allowed by `PLANALIGN_API_CORS_ORIGINS` or is the API's own address (for `/api/docs`, and Studio in production mode). The plain `http://` form of the own address is refused when the request is known to be HTTPS: `PLANALIGN_API_COOKIE_SECURE=true`, or, with it unset, `X-Forwarded-Proto: https` from a trusted proxy (the same rule that sets the cookie's `Secure` flag); list the `https://` origin in `PLANALIGN_API_CORS_ORIGINS` instead. The cookie is marked `Secure` when the request arrived over HTTPS; `X-Forwarded-Proto` counts only when the direct TCP peer is loopback or listed in `PLANALIGN_API_TRUSTED_PROXIES` (comma-separated or a JSON list of proxy IPs or CIDRs, e.g. `10.0.0.5`; list proxy hosts only, never a range that also contains clients), and only its rightmost value is used. The launchers start uvicorn with proxy headers off, so the API, not uvicorn, decides which proxies to trust; a warning is logged once when an untrusted peer reports HTTPS. Set `PLANALIGN_API_COOKIE_SECURE=true` to always mark the cookie `Secure` (recommended behind HTTPS and required with chained proxies, where the rightmost value may not reflect the browser), `false` to never, or leave it blank for detection. `VITE_`-prefixed environment variables are compiled into the public frontend bundle and must never hold tokens or other secrets. When set, `PLANALIGN_API_TOKEN` must be at least 16 non-whitespace characters, use at least 5 different characters, and not be one block repeated (such as `abcdabcdabcdabcd`); other values fail startup validation (leave it unset to disable token authentication on loopback). Generated tokens, for example from `python -c "import secrets; print(secrets.token_urlsafe(32))"`, hex strings or UUIDs, pass. `planalign studio` does not pass the token to the frontend (npm/Vite) process. Token comparison is constant-time and rejects empty supplied tokens.
- **Wrong-token throttling** — every token check (Studio sign-in, `Authorization: Bearer`, `X-API-Token`, WebSocket handshakes) shares one per-client limit: after 10 wrong tokens within 5 minutes, that client gets `429` with `Retry-After` (WebSocket: close code 1008) for 60 seconds, whatever token it sends, before any comparison. A correct token clears the count; requests without a token and session-cookie requests are never counted; other clients are unaffected. The API tracks at most 4,096 clients, dropping the least recently seen unlocked ones first, and counts an IPv6 /64 as one client. The client is the direct TCP peer, or, when the peer is loopback or in `PLANALIGN_API_TRUSTED_PROXIES`, the `X-Forwarded-For` entry read from the right past trusted hops (`ip`, `ip:port` and `[ipv6]:port` forms are accepted). When the client cannot be told apart from others — no peer address, the API's own non-loopback bind address, or a trusted peer that sent no usable `X-Forwarded-For` — nothing is throttled, as before. Throttling therefore needs clients to reach the API directly, or through a proxy that sets `X-Forwarded-For` to the client's address and is on loopback or listed in `PLANALIGN_API_TRUSTED_PROXIES`. **Requests through Studio's Vite dev server (`planalign studio`, `npm run dev`) are not throttled:** its proxy removes any client-supplied `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host` and `Forwarded` headers and adds none, so every browser behind it looks alike, and `planalign studio` does not change `PLANALIGN_API_TRUSTED_PROXIES`. For the same reason the Vite proxy answers `404` to `/api/docs`, `/api/redoc` and `/api/openapi.json`; open the docs on the API's own port instead. When the API is bound to a non-loopback host without a token, a security warning is logged and all routes are unauthenticated — do not run this configuration outside a trusted network segment.
- **Cross-origin state changes** — with or without a token, the API answers `403` to any request other than `GET`, `HEAD` or `OPTIONS` unless it carries exactly one `Origin` that is listed in `PLANALIGN_API_CORS_ORIGINS` or is the API's own address (`Origin: null` is never allowed). A request without `Origin` is refused when any `Sec-Fetch-Site` value is other than `same-origin` or `none`. Requests without an `Origin` (CLI, scripts, curl) are unaffected, and requests carrying a valid `Authorization: Bearer` or `X-API-Token` header are exempt. Studio's pages are served with `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'`, as are API responses.
- **Production Studio serving** — `planalign studio --production` runs the API without auto-reload and serves the built Studio (`planalign_studio/dist`, or the `dist` folder named by `PLANALIGN_API_STUDIO_DIR`) from the API's own origin, with no Vite or npm process. A blank `PLANALIGN_API_STUDIO_DIR` is unset; a folder containing `package.json` or `node_modules`, or whose `index.html` is not a regular file inside it, is refused at startup. Only production mode serves Studio files: other modes pass an empty `PLANALIGN_API_STUDIO_DIR` to the API, which also overrides `.env`. Studio files answer only `GET`/`HEAD` requests that no API route matched, never paths under `/api` or `/ws`. Every file, `index.html` included, must resolve to a regular file inside the build folder with no path part starting with `.`; anything else that exists (dotfiles, directories, symbolic links leaving the folder or pointing at a dot path, link loops, over-long names) answers `404`, and client routes get `index.html`, or `503` while it is missing. Studio files carry `Content-Security-Policy: default-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'` (no inline scripts or styles; same-origin WebSockets need a browser that applies `'self'` to them, such as Safari 15.4 or later), plus the same `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer` as API responses; files outside `/assets/` are served with an ETag of their content, and `If-None-Match` requests get `304` with the same headers. API responses keep `default-src 'none'`, and `/api/docs` keeps its own policy. The Studio files themselves are public (the sign-in page is part of them); every `/api` route and WebSocket keeps the token gate. Because Studio and the API share one origin, sign-in, state changes and WebSocket handshakes from that origin pass the origin checks below without a `PLANALIGN_API_CORS_ORIGINS` entry; the own origin is derived from the allowlisted `Host` header and the scheme the API sees, and a plain `http://` own origin is not accepted when the request is known to be HTTPS (see the session cookie rule below). Development mode prints a note when it binds beyond loopback.
- **CORS validation** — `PLANALIGN_API_CORS_ORIGINS` takes a comma-separated or JSON list of `scheme://host[:port]` origins (default: `http://localhost:5173` and `http://127.0.0.1:5173`, the Studio dev server's default port). Entries containing `*`, `null`, a path, or anything other than `http`/`https` are rejected at startup on every bind host, because the API allows credentials. A trailing slash, upper-case host and default port (`:80`/`:443`) are normalised away. `planalign studio` sets it, unless it is already set, to the addresses it serves Studio from: `localhost`, `127.0.0.1`, the bind address, and each host in `PLANALIGN_STUDIO_ALLOWED_HOSTS` (http and https); it prints the list when binding beyond loopback.
- **Scoped storage resolution** — API requests resolve databases to scenario/workspace storage; the legacy project-database fallback is disabled unless the development-only `PLANALIGN_API_ALLOW_PROJECT_DB_FALLBACK` flag is set. Artifact download routes validate paths against traversal.
- **Result databases are read with external access off** — the API and Studio (including the evidence-pack, optimizer, ensemble and calibration readers they run in-process) open scenario, run and ensemble result databases with DuckDB external access disabled, extension autoloading off and the configuration locked, so a database file cannot read other server files or reach the network. A database whose file or DuckDB sidecar files (`.wal`, `.wal.recovery`, `.wal.checkpoint`, `.tmp`) are symbolic links is refused. Comparison exports attach the selected databases to a connection that can reach only those files, a private spill directory and a fresh staging directory. Calibration refuses a source database whose snapshot tables are views.

WebSocket telemetry endpoints (`/ws/simulation/{run_id}`, `/ws/batch/{batch_id}`) require an `Origin` allowed by `PLANALIGN_API_CORS_ORIGINS` or equal to the API's own address (as for HTTP state changes, including refusing the plain `http` form when the request is known to be HTTPS); missing or disallowed Origins are closed with policy-violation code 1008. When `PLANALIGN_API_TOKEN` is set, WebSocket handshakes authenticate with the `planalign_session` cookie (sent automatically by the browser after Studio sign-in) or an `Authorization: Bearer <token>` header; unauthenticated connections are closed with code 1008. Query-string tokens are not accepted. An open socket is closed with code 4401 (`Session ended`) as soon as its session signs out, and within 5 seconds of its session expiring or its credentials no longer matching the configured token; Studio then asks `GET /api/auth/session` and reconnects if the browser is still signed in (for example after signing in again in another tab), and shows sign-in otherwise. Without a token there is no session and sockets are not watched.

### Git remote trust boundary (workspace sync)

`POST /api/sync/init` and `planalign sync init` accept a Git remote URL that the server will contact. Every remote URL passes a policy gate (`planalign_api/services/remote_policy.py`) at initialization and again before every `fetch`, `pull`, and `push` against the stored `origin` URL(s), and Git always receives the normalized, validated URL:

- **URL syntax and host rules** — URLs containing `#`, `?`, `\`, `%`, whitespace, or control characters are rejected. At most one `@` is permitted in the authority, userinfo must match `^[A-Za-z0-9._-]+(:[^@/\s]*)?$`, and neither the user nor the host may start with `-`. Git-style authority parsing must agree with `urllib.parse` on the host, and numeric/hex/octal host strings are rejected unless they round-trip as canonical dotted-quad IPv4 addresses.
- **Scheme allowlist and transport restrictions** — only `https` and `ssh` (including scp-style `user@host:path`) are accepted by default. Widen only deliberately via `PLANALIGN_API_GIT_REMOTE_ALLOWED_SCHEMES` (comma-separated, e.g. `https,ssh,git`). `file://`, local filesystem paths, and `ext::`/helper transports are always rejected. Every Git network operation runs with `GIT_TERMINAL_PROMPT=0`, `http.followRedirects=false`, `protocol.allow=never`, and explicit `protocol.<scheme>.allow=always` entries for the configured network schemes, written into local `.git/config` and re-asserted via process-level Git config overrides on each operation.
- **Symlink protection and staging allowlist** — `core.symlinks=false` is set at initialization and re-asserted before every pull, and a post-pull check removes any symlinks created on disk. Sync staging only adds an explicit allowlist of workspace and scenario configuration files (`workspace.json`, `base_config.yaml`, `scenarios/*/scenario.json`, `scenarios/*/overrides.yaml`) plus `.gitignore`; symlinks, runtime/build directories (`dbt_project/`, `calibration_jobs/`, `runs/`, `checkpoints/`, `target/`), and `.planalign-sync.yaml` are never staged.
- **Host allowlist (optional)** — set `PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS` to a comma-separated list of exact hosts or domain suffixes (e.g. `git.corp.example.com`). Empty (default) permits any public host.
- **Private-network blocking** — hostnames are resolved via DNS and *every* returned address (unwrapping IPv4-mapped IPv6 addresses) must be a globally reachable unicast address (`is_global`, excluding multicast and reserved ranges) unless `PLANALIGN_API_GIT_REMOTE_ALLOW_PRIVATE_NETWORKS=true` — enable it only for deployments that legitimately sync to an internal Git server on a trusted network. Client responses return a generic `"Remote host is not an allowed destination"` error without revealing resolved IP addresses; full details are logged server-side.
- **Credential handling and redaction** — all userinfo is removed from `scheme://` URLs in API responses (including `GET /api/sync/config` and `GET /api/sync/status`), sync log entries, server logs, and error messages (plain scp-style `git@host:path` without secrets remains readable). `.planalign-sync.yaml` stores only the credential-free URL, is excluded via `.gitignore`, and is never committed; existing sync config files containing credentials are automatically rewritten without them on load, and a `.planalign-sync.yaml` tracked by an earlier version is removed from the sync repo on the next push. A token already pushed in earlier commits stays in that remote's history: rotate it. Any authenticated remote URL resides only in `.git/config`, and `.planalign-sync.yaml`, `.planalign-sync-log.json`, and `.git/config` are written with mode `0600` on POSIX systems.
- Rejected URLs return HTTP 400 from the API and exit non-zero from the CLI, without creating the repository or contacting any host.

### File permissions and temporary files

- **Private files by default** — both the API server and CLI apply a restrictive POSIX umask (`0077`) at startup so newly created databases, census copies, exports, logs, and configs are readable only by the account running PlanAlign (child processes inherit it; no-op on Windows). Operators who intentionally share files with a dedicated service group can override the mask with `PLANALIGN_UMASK` (an octal string such as `027`); invalid values log a warning and fall back to `077`.
- **Upgrading existing installs** — the umask applies only to newly created files and directories. On existing deployments, run a one-time `chmod -R go-rwx <workspaces_dir>` to tighten permissions on previously written workspaces and databases.
- **Private scratch directories** — workspace exports no longer write into a shared `<tmp>/planalign_exports` directory. Single and bulk exports, as well as calibration scratch copies, use private per-operation temporary directories that are removed once no longer needed. Bulk-export archives can be downloaded repeatedly until one hour after the export finished, or until `DELETE /api/workspaces/bulk-export/{operation_id}` (`409` while the export is still running). At most 10 finished exports with archives are kept, oldest first removed; expired archives are removed every minute and all are removed when the API shuts down.
- **Import audit user** — the import audit log records the `X-User-Id` header only when it is 1–128 printable characters with no control or line-break characters; any other value is recorded as `unknown`.

### Hardening checklist for non-local deployments

1. Set a strong `PLANALIGN_API_TOKEN` in the backend environment only (never in `VITE_*` frontend variables, which are public in the built bundle); Studio users sign in through the session form.
2. Set explicit `PLANALIGN_API_CORS_ORIGINS` (never `*`).
3. Terminate TLS in front of the API (reverse proxy such as nginx/Caddy) so traffic is encrypted; the API itself serves plain HTTP. Set `PLANALIGN_API_COOKIE_SECURE=true` so the `planalign_session` cookie is always issued with `Secure`, or list the proxy's address in `PLANALIGN_API_TRUSTED_PROXIES` if it is not on loopback.
4. Serve Studio with `planalign studio --production` after building it, and restrict the API port (and the frontend port, if development mode is used) with a host firewall to known client addresses.
5. Leave `PLANALIGN_API_ALLOW_PROJECT_DB_FALLBACK` unset in production.
6. Run the service under a dedicated low-privilege account (systemd/supervisor) and, on existing installs, run a one-time `chmod -R go-rwx` on the workspaces directory (new files are already private by default; set `PLANALIGN_UMASK` only if group access is intentionally required).
7. If workspace sync is exposed, restrict destinations with `PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS` and keep `PLANALIGN_API_GIT_REMOTE_ALLOW_PRIVATE_NETWORKS` disabled unless the network is trusted.

### Calculated-field expression evaluator (data import)

Import field mappings support `calculated_field` transformations whose expressions are supplied via the mapping API and persisted in workspace `mapping.json`/template files. These expressions are **not** evaluated with Python `eval()`/`exec()`. `planalign_api/services/mapping_engine.py` parses each expression with `ast.parse(..., mode="eval")` and enforces a grammar whitelist before interpreting it directly:

- Allowed: arithmetic operators (`+`, `-`, `*`, `/`), unary plus/minus, string/int/float literals, and references to exact existing DataFrame columns.
- Rejected: function calls, attribute access, subscripts/slicing, comprehensions, lambdas, walrus assignments, f-strings, boolean/comparison/bitwise operators, unknown column names, and any other node type.
- No Python globals or builtins are exposed to expressions at any point.

Do not reintroduce dynamic evaluation (`eval`, `exec`, `compile`, pandas `.eval`/`.query`) on user- or config-supplied expressions; extend the whitelist interpreter deliberately if new operators are ever required.

## Data Handling

- **Census data is PII.** Input files under `data/`, runtime outputs under `var/`, and all `*.duckdb` databases are git-ignored — never commit them. Verify before pushing: `git status --ignored data/ var/ dbt/*.duckdb`.
- **Database isolation**: each scenario runs against its own DuckDB file; batch and Studio runs never share state across scenarios.
- **Workspace sync** (`planalign sync`) pushes workspace *configuration* to a Git remote you control. Review what a workspace contains before syncing it to a shared remote, and use a private repository.
- **Excel exports** contain employee-level projections; treat them with the same controls as the source census.
- **File-system permissions** are the primary access control for databases and exports — restrict the deployment directory accordingly.

## Audit & Traceability

Security-relevant properties of the simulation engine itself:

- **Immutable event trail**: every modeled event carries a UUID, timestamp, and provenance keys (`scenario_id`, `plan_design_id`, `simulation_year`).
- **Deterministic reproducibility**: identical inputs + seed + software version reproduce identical outputs, enabling independent verification.
- **Export metadata**: batch exports embed the git commit SHA, software version, seed, and configuration for traceability.

## Dependencies & Supply Chain

- Runtime dependencies are pinned or floored in `pyproject.toml` and mirrored in `requirements.txt`; the resolved graph is locked in `uv.lock`.
- `pyproject.toml` is the dependency declaration and holds the core runtime pins (DuckDB, dbt-core, dbt-duckdb, Pydantic); verify them against `requirements.txt` and `uv.lock` using the [release checklist](docs/VERSIONING_GUIDE.md#release-checklist). Upgrade deliberately, not opportunistically.
- The Studio frontend bundles **all** assets locally via Vite. Never add CDN `<script>`/`<link>` tags or import maps to `index.html` — this is both a security and a corporate-firewall requirement.
- Report vulnerable-dependency findings through the same private channel as code vulnerabilities.
- A `pip-audit` CI gate (`python-dependency-audit` job, `.github/workflows/ci.yml`) runs on every PR/push against `requirements.txt`, `requirements-dev.txt` and an export of `uv.lock`. It fails the build on any advisory not explicitly listed below — new findings must be remediated or added here with justification, never silently ignored in CI.

### Approved Python Dependency Exceptions

The dated upgrade records below describe validation of the versions used at
that time; they are historical evidence, not the current dependency inventory.

`pytest`/`pytest-cov`/`pytest-mock`/`pytest-xdist`/`pytest-split` and `mkdocs`/`mkdocs-material`/`pymdown-extensions` were bumped directly (2026-09-21) — no longer exceptions. Verified: full fast suite (2,776 tests) plus the `--splits`/`--group`/`--cov` flags CI's sharded job relies on all pass unchanged under pytest 9.1.1.

`dbt-core` 1.8.8 -> 1.9.11, `dbt-duckdb` 1.8.1 -> 1.9.6, and `duckdb` 1.0.0 -> 1.1.3 were bumped (#705 phase 2, 2026-09-21), which pulled `dbt-common` to 1.39.0, `deepdiff` to 8.6.2, and `protobuf` to 6.33.6 via the resolver -- clearing the four exceptions below. Verified: fast suite (2,766 tests, plus 10 pre-existing local-only tests not tracked in git) and the full `multi_year_invariants`/`edge_config_matrix` integration suite (68 tests) pass; a same-config 5-year simulation (2025-2029, seed 42) run in parallel on an isolated DB against both the old and new engine pins produced byte-identical `fct_yearly_events` and `fct_workforce_snapshot` on every business column (compensation, deferral rates, event counts, ages, tenure) -- the only differences were the expected non-deterministic `created_at`/`snapshot_created_at` timestamps and float64 last-bit noise (max abs diff 1.4e-17) in 1,079 of 93,904 rows' diagnostic `event_probability` column, not used in any decision logic. The bump also surfaced a real dbt-core 1.9 breaking change: a bare `data_tests:` key in `dbt/tests/schema.yml` (used as directory-scoped config with `+severity`/`+store_failures`/`+schema`) is only valid as a list of test definitions per dbt's own docs, not `+`-prefixed config -- dbt-core 1.8 silently tolerated it, 1.9 correctly rejects it. Consolidated into `dbt_project.yml`'s existing `data_tests:` block, the only supported location for this config.

There are currently **no active Python `pip-audit` exceptions**. The previously tracked `sqlparse` (`PYSEC-2026-3696`–`3699`, `PYSEC-2026-3923`, fixed in `0.6.0` / locked at `0.6.1`, #1191) and `black` (`PYSEC-2024-48`, `PYSEC-2026-2120`, `PYSEC-2026-2121`, fixed in `26.3.1` / pinned at `26.10.1`) entries have been resolved and removed from `.github/workflows/ci.yml`.

### Approved Studio Dependency Exceptions

Temporary `npm audit` exceptions for `planalign_studio`, listed in `planalign_studio/scripts/audit-dependencies.mjs`. Any other high or critical advisory fails CI, and so does an exception past its review date. Owner: crzyc98.

| Advisory | Package | Fix version | Review by | Exposure assessment |
|---|---|---|---|---|
| none | | | | |

## Scope

In scope: the `planalign_*` Python packages, the dbt project, the Studio frontend, and the CLI.
Out of scope: vulnerabilities requiring physical access, social engineering, or misconfiguration explicitly warned against in this document (e.g., running non-loopback without a token).
