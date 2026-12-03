"""
Studio command - Launch PlanAlign Studio (API + Frontend)

Starts both the FastAPI backend and the React/Vite frontend.
"""

from __future__ import annotations

import ipaddress
import json
import os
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

if TYPE_CHECKING:
    from planalign_api.config import APISettings

console = Console()

_LOOPBACK_HOSTS = LOOPBACK_HOSTS
_WILDCARD_HOSTS = {"0.0.0.0", "::", "[::]"}


def _repair_workspaces_on_startup() -> None:
    """
    Run workspace repair on startup to fix any corrupted JSON files.

    This ensures the studio can start even if workspaces were corrupted
    by crashes, sync issues, or other problems.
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


def _kill_port_windows(port: int) -> None:
    """Kill processes using the specified port on Windows."""
    result = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"],
        capture_output=True,
        text=True,
    )
    pids_to_kill: set[int] = set()
    for line in result.stdout.splitlines():
        if f":{port}" in line and "LISTENING" in line:
            parts = line.split()
            try:
                pids_to_kill.add(int(parts[-1]))
            except (ValueError, IndexError):
                continue
    for pid in pids_to_kill:
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
        )
    if pids_to_kill:
        time.sleep(0.5)


def _port_is_free_windows(port: int) -> bool:
    result = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True
    )
    return not any(
        f":{port}" in line and "LISTENING" in line
        for line in result.stdout.splitlines()
    )


def _unix_listener_pids(port: int) -> list[int]:
    result = subprocess.run(
        ["lsof", "-tiTCP:" + str(port), "-sTCP:LISTEN"],
        capture_output=True,
        text=True,
        check=False,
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
    """Resolve an explicit CLI host or the API's safe environment default."""
    configured_host = (
        host if host else os.environ.get("PLANALIGN_API_HOST", "127.0.0.1")
    )
    if configured_host == "auto":
        return _detect_lan_ip()
    return configured_host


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
            console.print(f"[red]{escape(str(error['msg']))}[/red]")
        raise SystemExit(1) from exc


def _api_trusted_proxies(bind_host: str, configured: str | None) -> str | None:
    """Add a specific non-loopback bind address to PLANALIGN_API_TRUSTED_PROXIES.

    Bound to a LAN address, the API sees Studio's Vite proxy (on this machine)
    connect from that address, not loopback. Trusting it, and only it, lets the
    API read each browser's address from the proxy's X-Forwarded-For.
    """
    host = bind_host.strip("[]")
    if host in _LOOPBACK_HOSTS or bind_host in _WILDCARD_HOSTS:
        return configured
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return configured
    if configured is None or not configured.strip():
        return host
    try:
        parsed = json.loads(configured)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, list):
        return configured if host in parsed else json.dumps([*parsed, host])
    entries = [item.strip() for item in configured.split(",")]
    return configured if host in entries else f"{configured},{host}"


def _frontend_env(bind_host: str, api_port: int, display_host: str) -> dict[str, str]:
    """Environment for npm and the Vite dev server, without the API token."""
    env = os.environ.copy()
    # Vite proxies to the API and never authenticates itself.
    env.pop("PLANALIGN_API_TOKEN", None)
    env.pop("VITE_API_URL", None)
    env.pop("VITE_WS_URL", None)
    env["PLANALIGN_API_HOST"] = bind_host
    env["PLANALIGN_API_PORT"] = str(api_port)
    env.setdefault(
        "PLANALIGN_STUDIO_ALLOWED_HOSTS",
        f"localhost,127.0.0.1,::1,{display_host.strip('[]')}",
    )
    return env


def _print_token_sign_in_notice(*, api_only: bool = False) -> None:
    """Inform the user that Studio prompts for the configured token on first load."""
    if api_only or not (os.environ.get("PLANALIGN_API_TOKEN") or "").strip():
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


def _warn_for_unsafe_bind(bind_host: str) -> None:
    """Display a prominent warning for unauthenticated network exposure."""
    if (
        bind_host in _LOOPBACK_HOSTS
        or (os.environ.get("PLANALIGN_API_TOKEN") or "").strip()
    ):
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


def launch_studio(
    api_port: int = 8000,
    frontend_port: int = 5173,
    host: str | None = None,
    api_only: bool = False,
    frontend_only: bool = False,
    no_browser: bool = False,
    verbose: bool = False,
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
    """
    bind_host = _resolve_bind_host(host)
    display_host = _url_host(bind_host)
    # studio.py is at planalign_cli/commands/studio.py
    # Go up 3 levels: commands/ -> planalign_cli/ -> project_root/
    project_root = Path(__file__).parent.parent.parent
    api_settings = _load_api_settings(bind_host, project_root / ".env")
    api_dir = project_root / "planalign_api"
    frontend_dir = project_root / "planalign_studio"

    # Validate directories exist
    if not api_only and not frontend_dir.exists():
        console.print(f"[red]Frontend directory not found: {frontend_dir}[/red]")
        raise SystemExit(1)

    if not frontend_only and not api_dir.exists():
        console.print(f"[red]API directory not found: {api_dir}[/red]")
        raise SystemExit(1)

    # Register signal handlers for cleanup
    signal.signal(signal.SIGINT, _cleanup_processes)
    signal.signal(signal.SIGTERM, _cleanup_processes)

    # Display startup info
    console.print()

    _warn_for_unsafe_bind(bind_host)
    console.print(
        Panel.fit(
            "[bold blue]PlanAlign Studio[/bold blue]\n"
            "[dim]Launching development servers...[/dim]",
            border_style="blue",
        )
    )
    console.print()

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

            # Determine output handling
            stdout = None if verbose else subprocess.DEVNULL
            stderr = None if verbose else subprocess.DEVNULL

            api_env = os.environ.copy()
            api_env["PLANALIGN_API_HOST"] = bind_host
            api_env["PLANALIGN_API_PORT"] = str(api_port)
            # Studio's sign-in and telemetry are only accepted from allowed origins,
            # so allow the address this command serves Studio from.
            api_env.setdefault(
                "PLANALIGN_API_CORS_ORIGINS",
                _studio_cors_origins(display_host, frontend_port),
            )
            _print_allowed_origins(bind_host, api_env["PLANALIGN_API_CORS_ORIGINS"])
            trusted_proxies = _api_trusted_proxies(
                bind_host, api_env.get("PLANALIGN_API_TRUSTED_PROXIES")
            )
            if trusted_proxies:
                api_env["PLANALIGN_API_TRUSTED_PROXIES"] = trusted_proxies

            # On Windows, use planalign_api.run which sets ProactorEventLoop
            # before uvicorn creates its event loop (required for subprocess support)
            # Use --reload-dir to restrict file watching to source code only.
            # Without this, watchfiles monitors .venv/site-packages and triggers
            # spurious reloads when dbt writes to dbt_common during simulation,
            # killing the subprocess with exit code 130 (SIGINT).
            reload_args = [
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
            ]

            if sys.platform == "win32":
                api_cmd = [
                    sys.executable,
                    "-m",
                    "planalign_api.run",
                    "--host",
                    bind_host,
                    "--port",
                    str(api_port),
                    *reload_args,
                ]
            else:
                api_cmd = [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "planalign_api.main:app",
                    "--host",
                    bind_host,
                    "--port",
                    str(api_port),
                    # The API decides which proxies to trust
                    # (PLANALIGN_API_TRUSTED_PROXIES), so uvicorn must not
                    # rewrite the client address and scheme first.
                    "--no-proxy-headers",
                    *reload_args,
                ]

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

        # Start frontend
        if not api_only:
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
                    [npm_cmd, "install"],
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
        _print_token_sign_in_notice(api_only=api_only)
        console.print()

        # Open browser
        if not no_browser and not api_only:
            try:
                import webbrowser

                webbrowser.open(f"http://{display_host}:{frontend_port}")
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
