"""Serve the built Studio (``npm run build``) from the API's own origin.

Used when PLANALIGN_API_STUDIO_DIR is set (``planalign studio --production``).
Studio files answer only requests no API route matched, so they never shadow
``/api/*`` or ``/ws/*``. Client-side routes get ``index.html``.
"""

from __future__ import annotations

from pathlib import Path

from starlette.responses import FileResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

STUDIO_BUILD_COMMAND = "cd planalign_studio && npm ci && npm run build"
# Set on requests answered with a Studio file, so the security headers
# middleware gives them the Studio policy.
STUDIO_PAGE_SCOPE_KEY = "planalign.studio_page"
# Everything the built app loads (scripts, styles, fonts, fetch and WebSocket
# calls) comes from its own origin. 'self' covers same-origin ws:/wss: in
# current browsers (CSP Level 3). The last four directives do not fall back to
# default-src, so they are set explicitly.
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


class StudioBuildMissingError(RuntimeError):
    """The configured Studio directory has no built index.html."""


def require_studio_build(studio_dir: Path) -> Path:
    """Return the resolved build directory, or raise naming the build command."""
    root = studio_dir.expanduser().resolve()
    if not (root / "index.html").is_file():
        raise StudioBuildMissingError(
            f"No Studio build at {root}. Build it with `{STUDIO_BUILD_COMMAND}`, "
            "or set PLANALIGN_API_STUDIO_DIR to a built Studio directory."
        )
    return root


def _is_unsafe_part(part: str) -> bool:
    return part.startswith(".") or any(c in _UNSAFE_PART_CHARACTERS for c in part)


class StudioFiles:
    """Router fallback that answers unmatched GET/HEAD requests with Studio files.

    Anything else, and any path under /api or /ws, goes to ``fallback`` (the
    router's normal 404). Dotfiles and paths that resolve outside the build
    directory, including through symlinks, are never served.
    """

    def __init__(self, studio_dir: Path, fallback: ASGIApp) -> None:
        self.root = require_studio_build(studio_dir)
        self.fallback = fallback

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = self._response(scope)
        if response is None:
            await self.fallback(scope, receive, send)
            return
        scope[STUDIO_PAGE_SCOPE_KEY] = True
        await response(scope, receive, send)

    def _response(self, scope: Scope) -> Response | None:
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
            return None
        parts = [part for part in scope["path"].split("/") if part]
        if parts and parts[0] in _API_PREFIXES:
            return None
        if any(_is_unsafe_part(part) for part in parts):
            return None
        file = self._file(parts)
        if file is not None:
            hashed = parts[0] == _HASHED_ASSETS_DIR
            return self._file_response(file, _IMMUTABLE if hashed else _REVALIDATE)
        if parts and parts[0] == _HASHED_ASSETS_DIR:
            return None  # a missing asset is a 404, not the app shell
        return self._file_response(self.root / "index.html", _REVALIDATE)

    def _file(self, parts: list[str]) -> Path | None:
        if not parts:
            return None
        candidate = self.root.joinpath(*parts).resolve()
        if candidate.is_relative_to(self.root) and candidate.is_file():
            return candidate
        return None

    @staticmethod
    def _file_response(path: Path, cache_control: str) -> FileResponse:
        return FileResponse(path, headers={"Cache-Control": cache_control})
