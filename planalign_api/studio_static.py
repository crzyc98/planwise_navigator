"""Serve the built Studio (``npm run build``) from the API's own origin.

Used when PLANALIGN_API_STUDIO_DIR is set (``planalign studio --production``).
Studio files answer only requests no API route matched, so they never shadow
``/api/*`` or ``/ws/*``. Client-side routes get ``index.html``.
"""

from __future__ import annotations

import os
import stat
from email.utils import parsedate
from pathlib import Path
from typing import Literal

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import FileResponse, PlainTextResponse, Response
from starlette.staticfiles import NotModifiedResponse
from starlette.types import ASGIApp, Receive, Scope, Send

STUDIO_BUILD_COMMAND = "cd planalign_studio && npm ci && npm run build"
# Set on requests answered with a Studio file, so the security headers
# middleware gives them the Studio policy.
STUDIO_PAGE_SCOPE_KEY = "planalign.studio_page"
# Everything the built app loads (scripts, styles, fonts, fetch and WebSocket
# calls) comes from its own origin. 'self' covers same-origin ws:/wss: in
# current browsers (CSP Level 3; Safari from 15.4). The last four directives do
# not fall back to default-src, so they are set explicitly.
STUDIO_CSP = (
    "default-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
# Vite writes content-hashed file names under assets/, so they never change.
_HASHED_ASSETS_DIR = "assets"
_IMMUTABLE = "public, max-age=31536000, immutable"
_REVALIDATE = "no-cache"
_API_PREFIXES = ("api", "ws")
_UNSAFE_PART_CHARACTERS = frozenset("\\:\x00")
_MAX_NAME_BYTES = 255
# Entries that only a source folder has; a build folder has neither.
_SOURCE_MARKERS = ("package.json", "node_modules")
_SHELL_UNAVAILABLE = "Studio is not available right now. Try again shortly."

_Absent = Literal["absent"]
_Refused = Literal["refused"]
_ABSENT: _Absent = "absent"
_REFUSED: _Refused = "refused"
_Lookup = tuple[Path, os.stat_result] | _Absent | _Refused


class StudioBuildError(RuntimeError):
    """The configured Studio directory is not a usable Studio build."""


def _is_unsafe_part(part: str) -> bool:
    return (
        part.startswith(".")
        or any(c in _UNSAFE_PART_CHARACTERS for c in part)
        or len(part.encode("utf-8", "surrogatepass")) > _MAX_NAME_BYTES
    )


def _lookup(root: Path, parts: list[str]) -> _Lookup:
    """Find a regular file under ``root`` for URL path ``parts``.

    Returns ``"absent"`` when nothing exists at that path and ``"refused"``
    when something exists but must not be served: a dotfile, a directory, or
    anything that resolves outside ``root`` or to a dot path inside it.
    """
    if any(_is_unsafe_part(part) for part in parts):
        return _REFUSED
    candidate = root.joinpath(*parts)
    try:
        os.lstat(candidate)
    except (FileNotFoundError, NotADirectoryError):
        return _ABSENT
    except (OSError, ValueError):
        return _REFUSED
    try:
        resolved = candidate.resolve(strict=True)
        file_stat = resolved.stat()
    except (OSError, RuntimeError):  # RuntimeError: symlink loop
        return _REFUSED
    if not resolved.is_relative_to(root) or not stat.S_ISREG(file_stat.st_mode):
        return _REFUSED
    if any(_is_unsafe_part(part) for part in resolved.relative_to(root).parts):
        return _REFUSED
    return resolved, file_stat


def require_studio_build(studio_dir: Path) -> Path:
    """Return the resolved build directory, or raise naming the build command."""
    root = studio_dir.expanduser().resolve()
    if any((root / marker).exists() for marker in _SOURCE_MARKERS):
        raise StudioBuildError(
            f"{root} is a Studio source folder. Set PLANALIGN_API_STUDIO_DIR to "
            "its built dist folder (for example planalign_studio/dist)."
        )
    if not root.is_dir() or not isinstance(_lookup(root, ["index.html"]), tuple):
        raise StudioBuildError(
            f"No Studio build at {root}. Build it with `{STUDIO_BUILD_COMMAND}`, "
            "or set PLANALIGN_API_STUDIO_DIR to a built Studio dist folder."
        )
    return root


def _is_not_modified(request: Headers, response: MutableHeaders) -> bool:
    """Whether the browser's cached copy is current (as Starlette StaticFiles)."""
    if if_none_match := request.get("if-none-match"):
        if if_none_match.strip() == "*":
            return True
        tags = [tag.strip().removeprefix("W/") for tag in if_none_match.split(",")]
        return response.get("etag") in tags
    since = request.get("if-modified-since")
    last_modified = response.get("last-modified")
    if since is None or last_modified is None:
        return False
    since_time, modified_time = parsedate(since), parsedate(last_modified)
    return bool(since_time and modified_time and since_time >= modified_time)


class StudioFiles:
    """Router fallback that answers unmatched GET/HEAD requests with Studio files.

    Anything else, any path under /api or /ws, and any path that exists but is
    refused (see ``_lookup``) goes to ``fallback`` (the router's normal 404).
    """

    def __init__(self, studio_dir: Path, fallback: ASGIApp) -> None:
        self.root = require_studio_build(studio_dir)
        self.fallback = fallback

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = self._response(scope)
        if response is None:
            await self.fallback(scope, receive, send)
            return
        if response.status_code in (200, 304):
            scope[STUDIO_PAGE_SCOPE_KEY] = True
        await response(scope, receive, send)

    def _response(self, scope: Scope) -> Response | None:
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
            return None
        parts = [part for part in scope["path"].split("/") if part]
        if parts and parts[0] in _API_PREFIXES:
            return None
        found = _lookup(self.root, parts) if parts else _ABSENT
        if found == _REFUSED:
            return None
        if isinstance(found, tuple):
            hashed = parts[0] == _HASHED_ASSETS_DIR
            return _file_response(scope, found, _IMMUTABLE if hashed else _REVALIDATE)
        if parts and parts[0] == _HASHED_ASSETS_DIR:
            return None  # a missing asset is a 404, not the app shell
        return self._shell(scope)

    def _shell(self, scope: Scope) -> Response:
        """index.html for client routes; 503 while it is missing (a rebuild)."""
        index = _lookup(self.root, ["index.html"])
        if isinstance(index, tuple):
            return _file_response(scope, index, _REVALIDATE)
        return PlainTextResponse(
            _SHELL_UNAVAILABLE,
            status_code=503,
            headers={"Cache-Control": "no-store", "Retry-After": "5"},
        )


def _file_response(
    scope: Scope, found: tuple[Path, os.stat_result], cache_control: str
) -> Response:
    path, file_stat = found
    response = FileResponse(
        path, stat_result=file_stat, headers={"Cache-Control": cache_control}
    )
    if _is_not_modified(Headers(scope=scope), response.headers):
        return NotModifiedResponse(response.headers)
    return response
