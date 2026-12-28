"""
PlanAlign API - FastAPI application entry point.

Run with:
    uvicorn planalign_api.main:app --reload --port 8000 --ws-max-size 4096
"""

import asyncio
import logging
import os
import platform
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# Windows requires ProactorEventLoop for asyncio subprocess support
# Must be set before any asyncio operations
if platform.system() == "Windows":
    asyncio.set_event_loop_policy(
        asyncio.WindowsProactorEventLoopPolicy()  # type: ignore[attr-defined]
    )

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.routing import APIRoute, iter_route_contexts
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from _version import __version__
from planalign_core.process_security import restrict_file_permissions

from .config import get_settings
from .trusted_hosts import TrustedHostMiddleware
from .errors import (
    GENERIC_500_DETAIL,
    REQUEST_ID_HEADER,
    new_request_id,
    normalize_request_id,
    sanitize_error,
    set_request_id,
)
from .auth import (
    DISALLOWED_ORIGIN_DETAIL,
    is_cross_origin_write,
    require_api_token,
    require_websocket_api_token,
    require_websocket_origin,
)
from .routers.artifact_downloads import router as artifact_downloads_router
from .routers import (
    auth_router,
    system_router,
    workspaces_router,
    scenarios_router,
    simulations_router,
    batch_router,
    comparison_router,
    files_router,
    templates_router,
    analytics_router,
    bands_router,
    promotion_hazard_router,
    ndt_router,
    imports_router,
    provenance_router,
    timeline_router,
    events_router,
    evidence_pack_router,
    report_router,
)
from .routers.vesting import router as vesting_router
from .routers.calibration import router as calibration_router
from .routers.optimizer import router as optimizer_router
from .routers.ensembles import router as ensembles_router
from .routers.param_fits import router as param_fits_router
from .routers.census_rollforward import router as census_rollforward_router
from .routers.census_guide import router as census_guide_router
from .session_sockets import run_while_authenticated
from .studio_static import STUDIO_CSP, STUDIO_PAGE_SCOPE_KEY, StudioFiles
from .token_throttle import forwarded_entries, parse_forwarded_ip
from .websocket.handlers import simulation_websocket, batch_websocket
from .websocket_limits import MAX_CLIENT_FRAME_BYTES, is_valid_channel_id
from .services.bulk_export_store import BULK_EXPORT_PRUNE_INTERVAL_SECONDS
from .services.current_result import CurrentResultIntegrityError
from .services.sql_security import has_glob_character
from .services.path_guard import (
    PathGuardError,
    ProtectedPathError,
    require_safe_path_component,
)
from .services.scenario_read_warning import (
    RUN_CONSISTENCY_HEADERS,
    ScenarioReadRef,
    build_scenario_read_headers,
)
from .storage.workspace_storage import WorkspaceStorage

# Configure logging to show in console
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

# /api/docs and /api/redoc render Swagger UI / ReDoc, which load their JS/CSS
# from cdn.jsdelivr.net and (ReDoc) Google Fonts, plus an inline bootstrap
# <script>/<style> FastAPI generates itself. They exist only when
# settings.serves_docs. Studio files (PLANALIGN_API_STUDIO_DIR) get STUDIO_CSP;
# every other response, those paths included, gets the locked-down policy.
_DOCS_PATHS = frozenset({"/api/docs", "/api/redoc"})
_DOCS_CSP = (
    "default-src 'none'; "
    "script-src https://cdn.jsdelivr.net 'unsafe-inline'; "
    "style-src https://cdn.jsdelivr.net https://fonts.googleapis.com 'unsafe-inline'; "
    "font-src https://fonts.gstatic.com; "
    "img-src https://fastapi.tiangolo.com data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'"
)
_API_CSP = "default-src 'none'; frame-ancestors 'none'"


_BASELINE_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


def _cors_headers(request: Request, allowed_origins: list[str]) -> dict[str, str]:
    """CORS headers for a response that never passes through CORSMiddleware."""
    origin = request.headers.get("origin")
    if origin is None or origin not in allowed_origins:
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Vary": "Origin",
    }


def _content_security_policy(
    request: Request, response: Response, docs_paths: frozenset[str]
) -> str:
    """Docs pages and Studio files get their own policy; all else is locked down."""
    if request.url.path in docs_paths and response.status_code == 200:
        return _DOCS_CSP
    if request.scope.get(STUDIO_PAGE_SCOPE_KEY):
        return STUDIO_CSP
    return _API_CSP


SCENARIO_READ_ROUTES = {
    "list_scenarios",
    "get_scenario",
    "get_scenario_config",
    "download_scenario_report",
    "export_scenario_results",
    "get_run_status",
    "get_run_telemetry",
    "list_runs",
    "get_run",
    "get_run_logs",
    "get_run_health",
    "get_scenario_run_health",
    "get_results",
    "export_results",
    "get_active_simulations",
    "get_run_details",
    "download_artifact",
    "compare_scenario_configs",
    "compare_scenarios",
    "compare_scenario_integrity",
    "get_scenario_run_changes",
    "get_dc_plan_analytics",
    "get_census_tie_out",
    "compare_dc_plan_analytics",
    "export_scenario_comparison",
    "compare_grandfathered_cost",
    "get_winners_losers",
    "get_winners_losers_employees",
    "get_vesting_years",
    "project_vesting_forfeitures",
    "get_ndt_available_years",
    "run_acp_test",
    "run_401a4_test",
    "run_415_test",
    "run_adp_test",
    "get_compliance_summary",
    "get_compliance_employees",
    "search_employees",
    "get_employee_timeline",
    "get_scenario_evidence_pack",
    "get_cross_scenario_evidence_pack",
    "list_events",
    "list_calibration_runs",
    "list_ensemble_jobs",
    "get_ensemble_cost_ranges",
}


_PATH_ID_PARAMS = ("workspace_id", "scenario_id")
# Safety bound on query-parameter scenario ids looked up for run headers.
# Routes validate their own limits first; this only bounds storage reads.
MAX_SCENARIO_READ_HEADER_IDS = 100


def require_safe_path_ids(request: Request) -> None:
    """Reject a malformed workspace or scenario id before a route touches disk.

    Raises PathGuardError, which the app maps to 400 in one handler.
    """
    for name in _PATH_ID_PARAMS:
        value = request.path_params.get(name)
        if value is not None:
            require_safe_path_component(value, label=name)


def _find_workspace(storage: WorkspaceStorage, scenario_id: str) -> str | None:
    return storage.find_workspace_id_for_scenario(scenario_id)


def _scenario_ids(request: Request) -> list[str]:
    values: list[str] = []
    direct = request.path_params.get("scenario_id") or request.query_params.get(
        "scenario_id"
    )
    if direct:
        values.append(direct)
    for name in ("scenario_a", "scenario_b", "baseline", "plan_a", "plan_b"):
        value = request.query_params.get(name)
        if value:
            values.append(value)
    values.extend(
        item.strip()
        for item in request.query_params.get("scenarios", "").split(",")
        if item.strip()
    )
    unique = list(dict.fromkeys(values))
    if len(unique) > MAX_SCENARIO_READ_HEADER_IDS:
        logging.getLogger(__name__).warning(
            "Scenario read names %d scenarios; run-consistency headers cover "
            "the first %d",
            len(unique),
            MAX_SCENARIO_READ_HEADER_IDS,
        )
    return unique[:MAX_SCENARIO_READ_HEADER_IDS]


def _scenario_refs(
    request: Request, storage: WorkspaceStorage
) -> list[ScenarioReadRef]:
    route = request.scope.get("route")
    workspace_id = request.path_params.get("workspace_id")
    scenario_ids = _scenario_ids(request)
    if getattr(route, "name", None) == "list_scenarios" and workspace_id:
        scenario_ids = [item.id for item in storage.list_scenarios(workspace_id)]
    refs: list[ScenarioReadRef] = []
    for scenario_id in scenario_ids:
        owner = workspace_id or _find_workspace(storage, scenario_id)
        if owner:
            refs.append(ScenarioReadRef(owner, scenario_id))
    return refs


def _scenario_read_headers_or_error(
    request: Request, workspaces_root: Path
) -> dict[str, str] | JSONResponse:
    """Build run-consistency headers, or the 500 that replaces the response."""
    try:
        storage = WorkspaceStorage(workspaces_root)
        return build_scenario_read_headers(storage, _scenario_refs(request, storage))
    except (PathGuardError, ProtectedPathError):
        # A malformed id was already answered by the route.
        return {}
    except CurrentResultIntegrityError:
        # The pointer content is internal; never echo the exception text.
        sanitize_error(
            logging.getLogger(__name__),
            "Current result integrity failure",
            event="Scenario read integrity failure",
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Current result integrity failure"},
        )
    except Exception:
        # Answer here so the 500 still passes through the security and CORS
        # middleware instead of escaping to the server error handler.
        sanitize_error(
            logging.getLogger(__name__),
            GENERIC_500_DETAIL,
            event="Scenario read header failure",
        )
        return JSONResponse(status_code=500, content={"detail": GENERIC_500_DETAIL})


def _register_scenario_read_headers(app: FastAPI, workspaces_root: Path) -> None:
    """Add run-consistency headers to successful scenario-scoped GETs only.

    Error responses (401/403/404/422...) never get them and trigger no storage
    reads, so unauthenticated callers learn nothing about scenarios or runs.
    """

    @app.middleware("http")
    async def add_scenario_read_headers(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        route_name = getattr(request.scope.get("route"), "name", None)
        if (
            request.method != "GET"
            or not 200 <= response.status_code < 300
            or route_name not in SCENARIO_READ_ROUTES
        ):
            return response
        headers = _scenario_read_headers_or_error(request, workspaces_root)
        if isinstance(headers, JSONResponse):
            return headers
        for name, value in headers.items():
            response.headers[name] = value
        return response


def _install_run_header_openapi(app: FastAPI) -> None:
    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        header_schema = {"schema": {"type": "string"}}
        for route in iter_route_contexts(app.routes):
            if (
                not isinstance(route.original_route, APIRoute)
                or route.name not in SCENARIO_READ_ROUTES
            ):
                continue
            operation = schema["paths"][route.path_format]["get"]
            for response in operation.get("responses", {}).values():
                headers = response.setdefault("headers", {})
                for header in RUN_CONSISTENCY_HEADERS:
                    headers[header] = header_schema
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]


def _is_local_client(request: Request) -> bool:
    """Whether the peer and every forwarded hop are loopback addresses."""
    hops = [request.client.host if request.client else ""]
    hops += forwarded_entries(request)
    addresses = [parse_forwarded_ip(hop) for hop in hops]
    return all(address is not None and address.is_loopback for address in addresses)


def require_local_docs_client(request: Request) -> None:
    """Without PLANALIGN_API_DOCS_ENABLED, serve docs only to this machine.

    PLANALIGN_API_HOST can differ from the address uvicorn really binds, so the
    request itself must come from loopback, not through a proxy.
    """
    if not _is_local_client(request):
        raise HTTPException(status_code=404, detail="Not Found")


async def _require_channel_id(websocket: WebSocket, channel_id: str) -> bool:
    """Refuse a WebSocket whose run or batch id is malformed, before accept."""
    if is_valid_channel_id(channel_id):
        return True
    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
    return False


def _register_docs_routes(app: FastAPI, *, local_only: bool) -> None:
    """Register OpenAPI schema and docs UI behind the optional API token."""
    docs_dependencies = [Depends(require_api_token)]
    if local_only:
        docs_dependencies.append(Depends(require_local_docs_client))

    @app.get(
        "/api/openapi.json",
        include_in_schema=False,
        dependencies=docs_dependencies,
    )
    async def openapi_schema() -> JSONResponse:
        return JSONResponse(app.openapi())

    @app.get(
        "/api/docs",
        include_in_schema=False,
        dependencies=docs_dependencies,
    )
    async def swagger_ui_html(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        return get_swagger_ui_html(
            openapi_url=f"{root_path}/api/openapi.json",
            title=f"{app.title} - Swagger UI",
        )

    @app.get(
        "/api/redoc",
        include_in_schema=False,
        dependencies=docs_dependencies,
    )
    async def redoc_html(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        return get_redoc_html(
            openapi_url=f"{root_path}/api/openapi.json",
            title=f"{app.title} - ReDoc",
        )


async def _prune_bulk_exports_periodically(
    interval_seconds: float = BULK_EXPORT_PRUNE_INTERVAL_SECONDS,
) -> None:
    """Remove expired bulk-export archives even when no export request arrives."""
    from .routers.workspaces import prune_bulk_exports

    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await asyncio.to_thread(prune_bulk_exports)
        except Exception:
            logging.getLogger(__name__).exception("Bulk export pruning failed")


def warn_if_root_reads_as_pattern(workspaces_root: Path) -> None:
    """Warn once when DuckDB would read the workspaces folder as a pattern.

    DuckDB treats ``*``, ``?`` and ``[`` anywhere in a file path as a glob, so
    under such a folder it can read a different, matching file.
    """
    resolved = str(workspaces_root.resolve())
    if has_glob_character(resolved):
        logging.getLogger(__name__).warning(
            "The workspaces folder %s contains *, ? or [, which DuckDB reads as "
            "a file pattern. Move it to a folder without these characters.",
            resolved,
        )


# Files the removed workspace sync feature left in the workspaces folder.
_SYNC_LEFTOVERS = (".git", ".planalign-sync.yaml", ".planalign-sync-log.json")


def note_leftover_sync_files(workspaces_root: Path) -> None:
    """Say once at startup that files left by workspace sync are not used.

    The files are left as they are: they may hold history that was never
    pushed. Hidden names are never workspaces, so nothing else reads them.
    """
    if any(os.path.lexists(workspaces_root / name) for name in _SYNC_LEFTOVERS):
        logging.getLogger(__name__).info(
            "The workspaces folder has files from workspace sync, which was "
            "removed. PlanAlign no longer uses them and leaves them as they are. "
            "See 'Files left by workspace sync' in docs/runbook.md."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler for startup/shutdown."""
    restrict_file_permissions()
    settings = get_settings()

    from .services.calibration_jobs import get_job_runner
    from .services.ensemble_jobs import fail_interrupted_ensembles
    from .services.simulation.recovery import fail_interrupted_simulations
    from .storage.workspace_storage import WorkspaceStorage

    # Startup: ensure workspaces directory exists
    settings.workspaces_root.mkdir(parents=True, exist_ok=True)
    warn_if_root_reads_as_pattern(settings.workspaces_root)
    note_leftover_sync_files(settings.workspaces_root)
    get_job_runner().recover()
    storage = WorkspaceStorage(settings.workspaces_root)
    fail_interrupted_simulations(storage)
    fail_interrupted_ensembles(storage)

    from .routers.workspaces import prune_bulk_exports

    await asyncio.to_thread(prune_bulk_exports)  # leftovers from earlier runs
    bulk_export_pruner = asyncio.create_task(_prune_bulk_exports_periodically())
    try:
        yield
    finally:
        from .routers.workspaces import clear_bulk_exports
        from .services.simulation.excel_export_worker import (
            shutdown_excel_export_executor,
        )

        bulk_export_pruner.cancel()
        await asyncio.wait({bulk_export_pruner})
        clear_bulk_exports()

        from .services.simulation.run_execution import active_process_registry

        await active_process_registry.stop_all()
        shutdown_excel_export_executor()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()
    # Debug logs can hold request detail, so they are on only in debug mode.
    logging.getLogger("planalign_api").setLevel(
        logging.DEBUG if settings.debug else logging.INFO
    )

    app = FastAPI(
        title="PlanAlign API",
        description="Backend API for PlanAlign Studio - Workforce Simulation Platform",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # Middleware registered later runs outside middleware registered earlier.
    # Order, outermost first: TrustedHost, security headers, cross-origin write
    # check, CORS, scenario-read headers. Responses produced by the inner three
    # (403s, integrity 500s) therefore still get the security headers.
    _register_scenario_read_headers(app, settings.workspaces_root)

    docs_paths = _DOCS_PATHS if settings.serves_docs else frozenset()

    app.add_middleware(  # type: ignore[call-arg, arg-type]
        CORSMiddleware,  # type: ignore[arg-type]
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=list(RUN_CONSISTENCY_HEADERS),
    )

    @app.middleware("http")
    async def reject_cross_origin_writes(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # App-wide rather than a router dependency, so every HTTP route
        # (including auth, docs and any router mounted later) is covered.
        if is_cross_origin_write(request):
            return JSONResponse(
                status_code=403,
                content={"detail": DISALLOWED_ORIGIN_DETAIL},
            )
        return await call_next(request)

    @app.middleware("http")
    async def add_security_headers(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request_id = normalize_request_id(request.headers.get(REQUEST_ID_HEADER))
        # Scope survives into the unhandled-exception handler; the
        # contextvar alone does not cross middleware/task boundaries.
        request.scope["request_id"] = request_id
        set_request_id(request_id)
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request_id
        response.headers.update(_BASELINE_SECURITY_HEADERS)
        response.headers["Content-Security-Policy"] = _content_security_policy(
            request, response, docs_paths
        )
        # API responses can hold employee data; Studio's own files may be cached.
        if not request.scope.get(STUDIO_PAGE_SCOPE_KEY):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(PathGuardError)
    async def path_guard_exception_handler(
        request: Request, exc: PathGuardError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ProtectedPathError)
    async def protected_path_exception_handler(
        request: Request, exc: ProtectedPathError
    ) -> JSONResponse:
        logging.getLogger(__name__).warning(
            "Refused protected path on %s %s: %s",
            request.method,
            request.url.path,
            exc,
        )
        return JSONResponse(
            status_code=404,
            content={"detail": "Resource not found"},
        )

    # Safety net for unhandled exceptions: full details stay in structured
    # server logs; callers only ever see a stable message plus a correlation ID.
    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        # Restore the correlation ID into the logging context; the
        # exception surfaced outside the middleware-managed task.
        request_id = request.scope.get("request_id")
        if request_id:
            set_request_id(request_id)
        sanitize_error(
            logging.getLogger(__name__),
            GENERIC_500_DETAIL,
            event=f"Unhandled error on {request.method} {request.url.path}",
        )
        return JSONResponse(
            status_code=500,
            content={"detail": GENERIC_500_DETAIL},
            # This response is built outside the middleware, so it sets the
            # same headers itself.
            headers={
                REQUEST_ID_HEADER: request_id or new_request_id(),
                **_BASELINE_SECURITY_HEADERS,
                "Content-Security-Policy": _API_CSP,
                "Cache-Control": "no-store",
                **_cors_headers(request, settings.cors_origins),
            },
        )

    # Include routers. The auth router handles Studio session sign-in/sign-out,
    # and the system router keeps /health public; its non-health endpoints
    # declare require_api_token directly because they expose system data.
    app.include_router(auth_router, prefix="/api/auth", tags=["Auth"])
    app.include_router(system_router, prefix="/api", tags=["System"])
    app.include_router(artifact_downloads_router, prefix="/api", tags=["Simulations"])
    protected_dependencies = [
        Depends(require_api_token),
        Depends(require_safe_path_ids),
    ]
    app.include_router(
        workspaces_router,
        prefix="/api/workspaces",
        tags=["Workspaces"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        scenarios_router,
        prefix="/api/workspaces",
        tags=["Scenarios"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        simulations_router,
        prefix="/api/scenarios",
        tags=["Simulations"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        batch_router,
        prefix="/api",
        tags=["Batch Processing"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        comparison_router,
        prefix="/api/workspaces",
        tags=["Comparison"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        census_guide_router,
        prefix="/api",
        tags=["Files"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        census_rollforward_router,
        prefix="/api/workspaces",
        tags=["Files"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        files_router,
        prefix="/api/workspaces",
        tags=["Files"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        templates_router,
        prefix="/api/templates",
        tags=["Templates"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        analytics_router,
        prefix="/api/workspaces",
        tags=["Analytics"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        bands_router,
        prefix="/api/workspaces",
        tags=["Bands"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        promotion_hazard_router,
        prefix="/api/workspaces",
        tags=["Promotion Hazard"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        vesting_router,
        prefix="/api",
        tags=["Vesting"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        ndt_router,
        prefix="/api/workspaces",
        tags=["NDT Testing"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        imports_router,
        prefix="/api/workspaces",
        tags=["Data Import"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        calibration_router,
        prefix="/api",
        tags=["Calibration"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        optimizer_router,
        prefix="/api",
        tags=["Optimizer"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        ensembles_router,
        prefix="/api",
        tags=["Ensembles"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        provenance_router,
        prefix="/api",
        tags=["Run Provenance"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        timeline_router,
        prefix="/api/workspaces",
        tags=["Timeline"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        events_router,
        prefix="/api/workspaces",
        tags=["Event Explorer"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        evidence_pack_router,
        prefix="/api/workspaces",
        tags=["Evidence Packs"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        report_router,
        prefix="/api/workspaces",
        tags=["Reports"],
        dependencies=protected_dependencies,
    )
    app.include_router(
        param_fits_router,
        prefix="/api/workspaces",
        tags=["Parameter Fit & Backtest"],
        dependencies=protected_dependencies,
    )

    _install_run_header_openapi(app)
    if settings.serves_docs:
        _register_docs_routes(app, local_only=not settings.docs_enabled)

    # WebSocket endpoints use an explicit check because HTTP dependencies do not
    # apply to WebSocket routes.
    @app.websocket("/ws/simulation/{run_id}")
    async def websocket_simulation(websocket: WebSocket, run_id: str):
        """WebSocket endpoint for simulation telemetry."""
        if not await require_websocket_origin(websocket):
            return
        if not await require_websocket_api_token(websocket):
            return
        if not await _require_channel_id(websocket, run_id):
            return
        await run_while_authenticated(
            websocket, simulation_websocket(websocket, run_id)
        )

    @app.websocket("/ws/batch/{batch_id}")
    async def websocket_batch(websocket: WebSocket, batch_id: str):
        """WebSocket endpoint for batch processing updates."""
        if not await require_websocket_origin(websocket):
            return
        if not await require_websocket_api_token(websocket):
            return
        if not await _require_channel_id(websocket, batch_id):
            return
        await run_while_authenticated(websocket, batch_websocket(websocket, batch_id))

    # Only requests no route matched reach Studio files, so /api and /ws
    # routes always win.
    if settings.studio_dir is not None:
        app.router.default = StudioFiles(settings.studio_dir, app.router.default)

    # Added last so it runs first: reject unknown Host headers before any
    # other middleware or route sees the request.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)

    return app


# Create the application instance
app = create_app()


if __name__ == "__main__":
    import uvicorn

    restrict_file_permissions()
    settings = get_settings()
    uvicorn.run(
        "planalign_api.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        ws_max_size=MAX_CLIENT_FRAME_BYTES,
        # The API decides which proxies to trust (PLANALIGN_API_TRUSTED_PROXIES).
        proxy_headers=False,
    )
