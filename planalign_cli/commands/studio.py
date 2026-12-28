"""
Studio command - Launch PlanAlign Studio (API + Frontend)

Starts both the FastAPI backend and the React/Vite frontend.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from planalign_api.trusted_hosts import LOOPBACK_HOSTS
from planalign_api.websocket_limits import MAX_CLIENT_FRAME_BYTES
from planalign_core.process_security import scrub_child_env

if TYPE_CHECKING:
    from planalign_api.config import APISettings

console = Console()

_LOOPBACK_HOSTS = LOOPBACK_HOSTS
# studio.py is at planalign_cli/commands/studio.py: commands/ -> planalign_cli/ -> root
_PROJECT_ROOT = Path(__file__).parent.parent.parent
_WILDCARD_HOSTS = {"0.0.0.0", "::", "[::]"}
# One host name label: letters, digits, and inner hyphens or underscores.
_HOST_LABEL = re.compile(r"[A-Za-z0-9]([A-Za-z0-9_-]{0,61}[A-Za-z0-9])?")


def _repair_workspaces_on_startup() -> None:
    """
    Run workspace repair on startup to fix any corrupted JSON files.

    This ensures the studio can start even if workspaces were corrupted
    by crashes or other problems.
    """
    try:
        from planalign_api.storage.workspace_storage import WorkspaceStorage

        console.print("[dim]Checking workspace integrity...[/dim]")

        storage = WorkspaceStorage()
        report = storage.repair_workspaces()

        if report["repairs"]:
            console.print(
                f"[yellow]⚠️ Repaired {len(report['repairs'])} corrupted file(s)[/yellow]"
            )
            for repair in report["repairs"]:
                action = repair.get("action", "unknown")
                file_path = repair.get("file", "unknown")
                reason = repair.get("reason", "")

                if action == "repaired":
                    console.print(
                        f"  [yellow]↳ Repaired:[/yellow] {Path(file_path).name}"
                    )
                    if repair.get("backup"):
                        console.print(f"    [dim]Backup: {repair['backup']}[/dim]")
                    if repair.get("salvaged_fields"):
                        console.print(
                            f"    [dim]Salvaged: {', '.join(repair['salvaged_fields'])}[/dim]"
                        )
                elif action == "created":
                    console.print(
                        f"  [yellow]↳ Created:[/yellow] {Path(file_path).name}"
                    )
                elif action == "failed":
                    console.print(
                        f"  [red]↳ Failed:[/red] {Path(file_path).name} - {reason}"
                    )

            console.print()
        else:
            console.print("[green]✓ All workspaces OK[/green]")

    except Exception as e:
        # Don't prevent studio from starting if repair fails
        console.print(f"[yellow]Warning: Workspace check failed: {e}[/yellow]")
        console.print("[dim]Continuing with startup...[/dim]")


def _get_npm_command() -> str:
    """
    Get the correct npm command for the current platform.

    On Windows, npm is typically npm.cmd. On macOS/Linux, it's just npm.
    Uses shutil.which() to find the correct executable.
    """
    # Try to find npm in PATH
    npm_path = shutil.which("npm")
    if npm_path:
        return npm_path

    # Fallback for Windows where shutil.which might not find .cmd
    if sys.platform == "win32":
        # Try common Windows npm locations
        for cmd in ["npm.cmd", "npm.exe"]:
            path = shutil.which(cmd)
            if path:
                return path

    # Default fallback
    return "npm"


# Track child processes for cleanup
_processes: list[subprocess.Popen] = []


def _kill_port(port: int) -> bool:
    """Kill processes using the specified port that belong to the current user.

    Safety: Only sends signals to processes owned by the current OS user.
    Uses SIGTERM first for graceful shutdown, escalating to SIGKILL only
    if the process does not exit within the timeout, and verifies that the
    listener is gone before returning.
    Cross-platform: works on both Unix (lsof) and Windows (netstat/taskkill).
    """
    try:
        if sys.platform == "win32":
            _kill_port_windows(port)
            return _port_is_free_windows(port)
        else:
            return _kill_port_unix(port)
    except Exception:
        return False


def _windows_listener_pid(line: str, port: int) -> int | None:
    """The PID from a netstat line that is listening on exactly ``port``.

    A line reads ``TCP  0.0.0.0:8000  0.0.0.0:0  LISTENING  1234``. The port
    is compared whole, so 8000 does not match 80001 or a remote address.
    """
    parts = line.split()
    if len(parts) < 5 or parts[3] != "LISTENING":
        return None
    if parts[1].rsplit(":", 1)[-1] != str(port):
        return None
    try:
        return int(parts[-1])
    except ValueError:
        return None


def _kill_port_windows(port: int) -> None:
    """Kill processes using the specified port on Windows."""
    result = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"],
        capture_output=True,
        text=True,
        env=scrub_child_env(os.environ),
    )
    pids_to_kill: set[int] = set()
    for line in result.stdout.splitlines():
        pid = _windows_listener_pid(line, port)
        if pid is not None:
            pids_to_kill.add(pid)
    for pid in pids_to_kill:
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            env=scrub_child_env(os.environ),
        )
    if pids_to_kill:
        time.sleep(0.5)


def _port_is_free_windows(port: int) -> bool:
    result = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"],
        capture_output=True,
        text=True,
        env=scrub_child_env(os.environ),
    )
    return not any(
        _windows_listener_pid(line, port) is not None
        for line in result.stdout.splitlines()
    )


def _unix_listener_pids(port: int) -> list[int]:
    result = subprocess.run(
        ["lsof", "-tiTCP:" + str(port), "-sTCP:LISTEN"],
        capture_output=True,
        text=True,
        check=False,
        env=scrub_child_env(os.environ),
    )
    return [int(value) for value in result.stdout.split() if value.isdigit()]


def _owned_unix_pids(pids: list[int], uid: int) -> list[int]:
    owned: list[int] = []
    for pid in pids:
        owner = subprocess.run(
            ["ps", "-p", str(pid), "-o", "uid="],
            capture_output=True,
            text=True,
            check=False,
            env=scrub_child_env(os.environ),
        ).stdout.strip()
        try:
            if owner and int(owner) == uid:
                owned.append(pid)
        except ValueError:
            continue
    return owned


def _kill_port_unix(port: int) -> bool:
    """Kill processes using the specified port on Unix/macOS."""
    current_uid = os.getuid()
    owned = _owned_unix_pids(_unix_listener_pids(port), current_uid)
    for pid in owned:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            continue
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and _unix_listener_pids(port):
        time.sleep(0.1)
    remaining = _owned_unix_pids(_unix_listener_pids(port), current_uid)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            continue
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and _unix_listener_pids(port):
        time.sleep(0.1)
    return _port_is_free_unix(port)


def _port_is_free_unix(port: int) -> bool:
    return not _unix_listener_pids(port)


def _port_is_free(port: int) -> bool:
    return (
        _port_is_free_windows(port)
        if sys.platform == "win32"
        else _port_is_free_unix(port)
    )


def _cleanup_processes(signum=None, frame=None):
    """Terminate all child processes."""
    for proc in _processes:
        if proc.poll() is None:  # Still running
            if sys.platform != "win32":
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    proc.terminate()
            else:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if sys.platform != "win32":
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        proc.kill()
                else:
                    proc.kill()
    if signum is not None:
        sys.exit(0)


def _detect_lan_ip() -> str:
    """Detect the LAN IP address for server deployments."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "localhost"


def _resolve_bind_host(host: str | None) -> str:
    """Resolve an explicit CLI host or the API's safe environment default.

    A blank flag falls through to ``PLANALIGN_API_HOST``, and a blank variable
    to loopback.
    """
    flag = (host or "").strip()
    variable = os.environ.get("PLANALIGN_API_HOST", "").strip()
    configured_host = flag or variable or "127.0.0.1"
    if configured_host == "auto":
        return _detect_lan_ip()
    bind_host = _checked_bind_host(configured_host)
    if bind_host is None:
        console.print(
            f"[red]Invalid host {escape(repr(configured_host))}. "
            "Use an IP address or a host name.[/red]"
        )
        raise SystemExit(1)
    return bind_host


def _checked_bind_host(host: str) -> str | None:
    """``host`` as the servers can bind it, or None when it is not acceptable.

    Accepted: an IP address or a host name, so nothing a shell could act on.
    A bracketed IPv6 address ("[::1]") is returned without the brackets. An
    IPv6 zone ("fe80::1%eth0") may hold any text, so it is refused.
    """
    if "%" in host:
        return None
    if host.startswith("[") and host.endswith("]"):
        inside = host[1:-1]
        return inside if _is_ip(inside, version=6) else None
    if _is_ip(host):
        return host
    name = host.removesuffix(".")
    named = len(name) <= 253 and all(
        _HOST_LABEL.fullmatch(label) for label in name.split(".")
    )
    return host if named else None


def _is_ip(text: str, version: int | None = None) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return version is None or address.version == version


def _url_host(bind_host: str) -> str:
    """Return a reachable, URL-safe host for a local browser."""
    if bind_host in _WILDCARD_HOSTS:
        bind_host = _detect_lan_ip()
    if ":" in bind_host and not bind_host.startswith("["):
        return f"[{bind_host}]"
    return bind_host


def _load_api_settings(bind_host: str, env_file: Path) -> "APISettings":
    """Read the API settings as the API process will, or exit on invalid ones.

    Uses the same environment and .env file, so the token check and the docs
    rule match the API exactly.
    """
    try:
        from planalign_api.config import APISettings

        return APISettings(_env_file=env_file, host=bind_host)  # type: ignore[call-arg]
    except ValidationError as exc:
        for error in exc.errors():
            name = ".".join(str(part) for part in error["loc"]) or "settings"
            console.print(f"[red]{escape(name)}: {escape(str(error['msg']))}[/red]")
        raise SystemExit(1) from exc


def _frontend_env(bind_host: str, api_port: int, display_host: str) -> dict[str, str]:
    """Environment for npm and the Vite dev server, without the API token."""
    # Vite proxies to the API and never authenticates itself.
    env = scrub_child_env(os.environ)
    env.pop("VITE_API_URL", None)
    env.pop("VITE_WS_URL", None)
    env["PLANALIGN_API_HOST"] = bind_host
    env["PLANALIGN_API_PORT"] = str(api_port)
    env.setdefault(
        "PLANALIGN_STUDIO_ALLOWED_HOSTS",
        f"localhost,127.0.0.1,::1,{display_host.strip('[]')}",
    )
    return env


def _print_token_sign_in_notice(
    settings: "APISettings", *, api_only: bool = False
) -> None:
    """Inform the user that Studio prompts for the configured token on first load."""
    if api_only or settings.api_token is None:
        return
    console.print(
        "[dim]Authentication is enabled — Studio will prompt for the API token on first load.[/dim]"
    )


def _studio_extra_hosts() -> list[str]:
    """Hosts from PLANALIGN_STUDIO_ALLOWED_HOSTS that can appear in an origin.

    Vite's leading-dot subdomain entries and wildcards cannot, so are skipped.
    """
    hosts: list[str] = []
    for entry in os.environ.get("PLANALIGN_STUDIO_ALLOWED_HOSTS", "").split(","):
        host = entry.strip().strip("[]")
        if not host or host.startswith(".") or any(c in host for c in "*/"):
            continue
        hosts.append(f"[{host}]" if ":" in host else host)
    return hosts


def _studio_cors_origins(display_host: str, frontend_port: int) -> str:
    """Return the addresses Studio is served from, as the API's allowed origins.

    Hosts named in PLANALIGN_STUDIO_ALLOWED_HOSTS get http and https origins,
    so Studio opened by a DNS name (for example http://studio-box:5173) works.
    """
    origins = [
        f"http://{host}:{frontend_port}"
        for host in ("localhost", "127.0.0.1", display_host)
    ]
    for host in _studio_extra_hosts():
        origins += [
            f"{scheme}://{host}:{frontend_port}" for scheme in ("http", "https")
        ]
    return json.dumps(list(dict.fromkeys(origins)))


def _print_allowed_origins(bind_host: str, cors_origins: str) -> None:
    """Show the API's allowed Studio origins when binding beyond loopback."""
    if bind_host in _LOOPBACK_HOSTS:
        return
    console.print(f"[dim]  Allowed Studio origins: {cors_origins}[/dim]")


def _warn_for_unsafe_bind(bind_host: str, settings: "APISettings") -> None:
    """Display a prominent warning for unauthenticated network exposure."""
    if bind_host in _LOOPBACK_HOSTS or settings.api_token is not None:
        return
    console.print(
        Panel.fit(
            "[bold red]SECURITY WARNING[/bold red]\n"
            f"Studio is binding to [bold]{bind_host}[/bold] without "
            "PLANALIGN_API_TOKEN.\n"
            "Anyone who can reach this host can access workspace and simulation data.",
            border_style="red",
        )
    )
    console.print()


# Use --reload-dir to restrict file watching to source code only. Without
# this, watchfiles monitors .venv/site-packages and triggers spurious reloads
# when dbt writes to dbt_common during simulation, killing the subprocess with
# exit code 130 (SIGINT).
_RELOAD_ARGS = (
    "--reload",
    "--reload-dir",
    "planalign_api",
    "--reload-dir",
    "planalign_evidence",
    "--reload-dir",
    "planalign_ensemble",
    "--reload-dir",
    "planalign_orchestrator",
    "--reload-dir",
    "config",
)
# Studio files that go into the build, for the out-of-date build warning.
# Tests, type declarations and tool configuration are left out.
_STUDIO_SOURCE_SUFFIXES = frozenset({".ts", ".tsx", ".css", ".html", ".js"})
_STUDIO_SOURCE_NAMES = frozenset({"package.json", "package-lock.json"})
_STUDIO_NON_SOURCE_MARKERS = (".test.", ".config.", ".d.ts")
_STUDIO_SKIP_DIRS = frozenset({"node_modules", "dist", "scripts"})


def _api_command(bind_host: str, api_port: int, *, reload: bool) -> list[str]:
    """The uvicorn command line for the API, with auto-reload only when asked."""
    reload_args = list(_RELOAD_ARGS) if reload else []
    if sys.platform == "win32":
        # planalign_api.run sets ProactorEventLoop before uvicorn creates its
        # event loop (required for subprocess support).
        return [
            sys.executable,
            "-m",
            "planalign_api.run",
            "--host",
            bind_host,
            "--port",
            str(api_port),
            *reload_args,
        ]
    return [
        sys.executable,
        "-m",
        "uvicorn",
        "planalign_api.main:app",
        "--host",
        bind_host,
        "--port",
        str(api_port),
        # The API decides which proxies to trust (PLANALIGN_API_TRUSTED_PROXIES),
        # so uvicorn must not rewrite the client address and scheme first.
        "--no-proxy-headers",
        "--ws-max-size",
        str(MAX_CLIENT_FRAME_BYTES),
        *reload_args,
    ]


def _is_build_input(name: str) -> bool:
    if name in _STUDIO_SOURCE_NAMES:
        return True
    return Path(name).suffix in _STUDIO_SOURCE_SUFFIXES and not any(
        marker in name for marker in _STUDIO_NON_SOURCE_MARKERS
    )


def _newest_studio_source(frontend_dir: Path) -> float:
    """Modification time of the newest Studio source file, or 0.0."""
    newest = 0.0
    for directory, subdirs, files in os.walk(frontend_dir):
        subdirs[:] = [
            d for d in subdirs if d not in _STUDIO_SKIP_DIRS and not d.startswith(".")
        ]
        for name in filter(_is_build_input, files):
            try:
                newest = max(newest, (Path(directory) / name).stat().st_mtime)
            except OSError:  # e.g. a dangling symlink; it is not a build input
                continue
    return newest


def _warn_if_build_looks_stale(build: Path, frontend_dir: Path) -> None:
    """Warn when a Studio source file is newer than the build (a hint only)."""
    from planalign_api.studio_static import STUDIO_BUILD_COMMAND

    try:
        built_at = (build / "index.html").stat().st_mtime
    except OSError:
        return
    if built_at < _newest_studio_source(frontend_dir):
        console.print(
            f"[yellow]Some Studio sources are newer than the build in "
            f"{escape(str(build))}. If Studio changed since it was built, "
            f"rebuild it with `{STUDIO_BUILD_COMMAND}`.[/yellow]"
        )


def _resolve_studio_build(frontend_dir: Path, configured: Path | None) -> Path:
    """Return the Studio build to serve, or exit naming the build command.

    A configured directory (PLANALIGN_API_STUDIO_DIR) is used as given. For the
    default planalign_studio/dist, a build older than the sources is a warning.
    """
    from planalign_api.studio_static import StudioBuildError, require_studio_build

    try:
        build = require_studio_build(configured or frontend_dir / "dist")
    except StudioBuildError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc
    if configured is None:
        _warn_if_build_looks_stale(build, frontend_dir)
    return build


def _development_servers(
    production: bool, api_only: bool, frontend_only: bool
) -> list[str]:
    """The development-only servers this launch starts."""
    if production:
        return []
    servers = [] if frontend_only else ["API auto-reload"]
    return servers if api_only else [*servers, "the Vite development server"]


def _warn_for_dev_servers_beyond_loopback(bind_host: str, servers: list[str]) -> None:
    """Note that development mode is not meant for serving other machines."""
    if not servers or bind_host in _LOOPBACK_HOSTS:
        return
    console.print(
        Panel.fit(
            "[bold yellow]Development mode[/bold yellow]\n"
            f"Studio is binding to [bold]{escape(bind_host)}[/bold] with "
            f"{' and '.join(servers)}.\n"
            "These are meant for development. To serve other machines, build "
            "Studio and run [bold]planalign studio --production[/bold].",
            border_style="yellow",
        )
    )
    console.print()


def _startup_mode(production: bool, api_only: bool) -> str:
    if not production:
        return "Launching development servers"
    return (
        "Serving the API without auto-reload"
        if api_only
        else ("Serving the built Studio")
    )


def _reachable_host(
    display_host: str, api_port: int, settings: "APISettings", *, serves_studio: bool
) -> str:
    """In production mode, an address the API accepts as Host for the browser.

    The browser reaches the API directly, so an address missing from the
    allowed hosts (such as the LAN address of a wildcard bind) would get 400.
    localhost is used instead when allowed, else the first allowed host.
    """
    from planalign_api.trusted_hosts import normalize_host

    allowed = [normalize_host(host) for host in settings.trusted_hosts]
    if normalize_host(display_host) in allowed:
        return display_host
    fallback = "localhost" if "localhost" in allowed else allowed[0]
    fallback = f"[{fallback}]" if ":" in fallback else fallback
    shown = "Studio is shown" if serves_studio else "the API is shown"
    console.print(
        f"[yellow]{escape(display_host)} is not in PLANALIGN_API_ALLOWED_HOSTS, "
        f"so {shown} at {escape(fallback)}. Add it to open "
        f"http://{escape(display_host)}:{api_port} from other machines.[/yellow]"
    )
    return fallback


def _api_environment(
    bind_host: str, api_port: int, studio_build: Path | None
) -> dict[str, str]:
    """Environment for the API child process."""
    env = os.environ.copy()
    env["PLANALIGN_API_HOST"] = bind_host
    env["PLANALIGN_API_PORT"] = str(api_port)
    # Only production mode serves Studio files. An empty value also overrides
    # a PLANALIGN_API_STUDIO_DIR in .env.
    env["PLANALIGN_API_STUDIO_DIR"] = str(studio_build) if studio_build else ""
    return env


def launch_studio(
    api_port: int = 8000,
    frontend_port: int = 5173,
    host: str | None = None,
    api_only: bool = False,
    frontend_only: bool = False,
    no_browser: bool = False,
    verbose: bool = False,
    production: bool = False,
):
    """
    Launch PlanAlign Studio (API backend + React frontend).

    Args:
        api_port: Port for the FastAPI backend (default: 8000)
        frontend_port: Port for the Vite dev server (default: 5173)
        host: Bind host override. Defaults to PLANALIGN_API_HOST or 127.0.0.1.
        api_only: Only start the API backend
        frontend_only: Only start the frontend
        no_browser: Don't open browser automatically
        verbose: Show detailed output from both servers
        production: One API process without auto-reload that also serves the
            built Studio (planalign_studio/dist or PLANALIGN_API_STUDIO_DIR);
            no Vite or npm. With api_only, serves the API alone.
    """
    if production and frontend_only:
        console.print(
            "[red]--production cannot be combined with --frontend-only.[/red]"
        )
        raise SystemExit(1)
    bind_host = _resolve_bind_host(host)
    display_host = _url_host(bind_host)
    project_root = _PROJECT_ROOT
    api_settings = _load_api_settings(bind_host, project_root / ".env")
    api_dir = project_root / "planalign_api"
    frontend_dir = project_root / "planalign_studio"

    # Validate directories exist (production mode checks the build instead)
    if not api_only and not production and not frontend_dir.exists():
        console.print(f"[red]Frontend directory not found: {frontend_dir}[/red]")
        raise SystemExit(1)

    if not frontend_only and not api_dir.exists():
        console.print(f"[red]API directory not found: {api_dir}[/red]")
        raise SystemExit(1)

    serves_build = production and not api_only
    studio_build = (
        _resolve_studio_build(frontend_dir, api_settings.studio_dir)
        if serves_build
        else None
    )

    # Register signal handlers for cleanup
    signal.signal(signal.SIGINT, _cleanup_processes)
    signal.signal(signal.SIGTERM, _cleanup_processes)

    # Display startup info
    console.print()

    _warn_for_unsafe_bind(bind_host, api_settings)
    _warn_for_dev_servers_beyond_loopback(
        bind_host, _development_servers(production, api_only, frontend_only)
    )
    console.print(
        Panel.fit(
            "[bold blue]PlanAlign Studio[/bold blue]\n"
            f"[dim]{_startup_mode(production, api_only)}...[/dim]",
            border_style="blue",
        )
    )
    console.print()
    if production:
        display_host = _reachable_host(
            display_host, api_port, api_settings, serves_studio=not api_only
        )

    # Run workspace repair before starting servers
    if not frontend_only:
        _repair_workspaces_on_startup()
        console.print()

    started_services = []

    try:
        # Start API backend
        if not frontend_only:
            if not _kill_port(api_port):
                console.print(
                    f"[red]API port {api_port} is still in use. "
                    "Stop the owning process or choose --api-port.[/red]"
                )
                raise SystemExit(1)
            console.print("[cyan]Starting API backend...[/cyan]")

            # Production mode keeps the API's logs (for a process manager).
            stdout = None if verbose or production else subprocess.DEVNULL
            stderr = None if verbose or production else subprocess.DEVNULL

            # In production mode Studio is served from the API's own origin,
            # which the API already trusts, so no allowed origin is added.
            api_env = _api_environment(bind_host, api_port, studio_build)
            if not production:
                # Studio's sign-in and telemetry are only accepted from allowed
                # origins, so allow the address the dev server serves from.
                api_env.setdefault(
                    "PLANALIGN_API_CORS_ORIGINS",
                    _studio_cors_origins(display_host, frontend_port),
                )
                _print_allowed_origins(bind_host, api_env["PLANALIGN_API_CORS_ORIGINS"])

            api_cmd = _api_command(bind_host, api_port, reload=not production)

            api_process = subprocess.Popen(
                api_cmd,
                cwd=str(project_root),
                env=api_env,
                stdout=stdout,
                stderr=stderr,
                start_new_session=sys.platform != "win32",
            )
            _processes.append(api_process)
            started_services.append(
                ("API Backend", f"http://{display_host}:{api_port}")
            )
            if studio_build is not None:
                started_services.append(("Studio", f"http://{display_host}:{api_port}"))

            # Wait for API to start
            time.sleep(2)
            if api_process.poll() is not None:
                console.print("[red]API backend failed to start[/red]")
                raise SystemExit(1)

            console.print(f"[green]  API bound to {bind_host}:{api_port}[/green]")
            if api_settings.serves_docs:
                console.print(
                    f"[dim]    Docs: http://{display_host}:{api_port}/api/docs[/dim]"
                )

        # Start the Vite dev server (development mode only)
        if not api_only and not production:
            if not _kill_port(frontend_port):
                console.print(
                    f"[red]Frontend port {frontend_port} is still in use. "
                    "Stop the owning process or choose --frontend-port.[/red]"
                )
                _cleanup_processes()
                raise SystemExit(1)
            console.print("[cyan]Starting frontend...[/cyan]")

            # Check if node_modules exists
            if not (frontend_dir / "node_modules").exists():
                console.print("[yellow]  Installing frontend dependencies...[/yellow]")
                npm_cmd = _get_npm_command()
                install_result = subprocess.run(
                    # The lockfile's exact versions, and no package scripts.
                    [npm_cmd, "ci", "--ignore-scripts"],
                    cwd=str(frontend_dir),
                    env=_frontend_env(bind_host, api_port, display_host),
                    capture_output=not verbose,
                    shell=(
                        sys.platform == "win32"
                    ),  # Use shell on Windows for .cmd files
                )
                if install_result.returncode != 0:
                    console.print(
                        "[red]  Failed to install frontend dependencies[/red]"
                    )
                    _cleanup_processes()
                    raise SystemExit(1)

            stdout = None if verbose else subprocess.DEVNULL
            stderr = None if verbose else subprocess.DEVNULL

            frontend_env = _frontend_env(bind_host, api_port, display_host)

            npm_cmd = _get_npm_command()
            frontend_process = subprocess.Popen(
                [
                    npm_cmd,
                    "run",
                    "dev",
                    "--",
                    "--port",
                    str(frontend_port),
                    "--host",
                    bind_host,
                ],
                cwd=str(frontend_dir),
                env=frontend_env,
                stdout=stdout,
                stderr=stderr,
                shell=(sys.platform == "win32"),  # Use shell on Windows for .cmd files
                start_new_session=sys.platform != "win32",
            )
            _processes.append(frontend_process)
            started_services.append(
                ("Frontend", f"http://{display_host}:{frontend_port}")
            )

            # Wait for frontend to start
            time.sleep(3)
            if frontend_process.poll() is not None:
                console.print("[red]Frontend failed to start[/red]")
                _cleanup_processes()
                raise SystemExit(1)

            console.print(
                f"[green]  Frontend bound to {bind_host}:{frontend_port}[/green]"
            )

        # Display summary
        console.print()
        table = Table(title="Running Services", show_header=True)
        table.add_column("Service", style="cyan")
        table.add_column("URL", style="green")

        for service, url in started_services:
            table.add_row(service, url)

        console.print(table)
        _print_token_sign_in_notice(api_settings, api_only=api_only)
        console.print()

        # Open browser
        if not no_browser and not api_only:
            try:
                import webbrowser

                studio_port = api_port if production else frontend_port
                webbrowser.open(f"http://{display_host}:{studio_port}")
                console.print("[dim]Opening browser...[/dim]")
            except Exception:
                pass

        console.print("[bold green]Studio is running![/bold green]")
        console.print("[dim]Press Ctrl+C to stop all services[/dim]")
        console.print()

        # Keep running until interrupted
        while True:
            # Check if processes are still running
            for proc in _processes:
                if proc.poll() is not None:
                    console.print("[yellow]A service stopped unexpectedly[/yellow]")
                    _cleanup_processes()
                    raise SystemExit(1)
            time.sleep(1)

    except KeyboardInterrupt:
        console.print("\n[yellow]Shutting down...[/yellow]")
        _cleanup_processes()
        console.print("[green]All services stopped[/green]")
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        _cleanup_processes()
        raise SystemExit(1)
