"""Keep absolute server paths out of what the API sends to clients (#1311).

Two tools:

- :func:`relative_to_root` turns a path a response model carries into one
  relative to a root the client already knows about (its workspace, the
  optimizer runs root, an ensemble root).
- :func:`redact_server_paths` replaces server directories in free text (job
  errors, run log lines) with neutral labels. The part of a path below the
  directory is kept, so a traceback still says which file and line.
- :class:`WorkspacePaths` shows the census path in a workspace or scenario
  config relative to the workspace, and turns what Studio sends back into the
  stored value again.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

from ..config import get_settings
from .path_guard import CensusOutsideWorkspaceError, PathGuardError
from .sql_security import (
    GLOB_CHARACTER_MESSAGE,
    SQLSecurityError,
    has_glob_character,
    validate_file_path,
)

if TYPE_CHECKING:
    from ..models.scenario import Scenario
    from ..storage.workspace_storage import WorkspaceStorage

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Where a config names its census. The engine reads ``setup``; ``data_sources``
# is the legacy key Studio still writes alongside it.
CENSUS_PATH_KEYS: tuple[tuple[str, str], ...] = (
    ("setup", "census_parquet_path"),
    ("data_sources", "census_parquet_path"),
)

# A root this short ("/", "C:\") would relabel every path in a message.
_MIN_ROOT_LENGTH = 4


def relative_to_root(path: str | Path, root: Path) -> str:
    """``path`` relative to ``root`` with forward slashes, or just its file name.

    A path outside ``root`` (a record from a moved workspace, say) is reduced
    to its file name so no directory outside the root is disclosed.
    """
    return relative_to_roots(path, [root]) or PureWindowsPath(str(path)).name


def relative_to_roots(path: str | Path, roots: Iterable[Path]) -> str | None:
    """``path`` relative to the first of ``roots`` that contains it, if any.

    Both sides are resolved first, so ``..`` segments and links never yield a
    relative path that climbs out of its root.
    """
    resolved = _resolved(Path(path))
    for root in roots:
        base = _resolved(root)
        if resolved.is_relative_to(base):
            return resolved.relative_to(base).as_posix()
    return None


def redact_server_paths(text: str, extra: Sequence[tuple[Path, str]] = ()) -> str:
    """Replace server directories in ``text`` with labels.

    ``extra`` names a caller's own directories and labels (a job's work
    folder, for one). They are replaced first, so a more specific label wins
    over the general ones for the workspaces root, the install directory, the
    Python environment, the temp directory and the home directory.
    """
    for pattern, label in _patterns(tuple(extra), _standard_roots()):
        text = pattern.sub(label.replace("\\", r"\\"), text)
    return text


@dataclass(frozen=True)
class WorkspacePaths:
    """Show a workspace's census path to clients, and take it back.

    The stored config keeps the census as the engine needs it (usually an
    absolute path). Clients see it relative to the workspace. A path saved
    before #1349 may still name another workspace and reads
    ``../<workspace id>/...``; runs refuse it. Anything outside the
    workspaces root shows only its file name. A relative path in the stored
    config (``data/census.parquet`` from the defaults) is shown as stored.
    """

    workspace_dir: Path
    workspaces_root: Path

    def census_for_client(self, stored: str) -> str:
        """The census path as clients see it."""
        if not Path(stored).is_absolute():
            # Absolute for the other OS (C:\..., UNC on POSIX): outside the root.
            foreign = PurePosixPath(stored).is_absolute() or (
                PureWindowsPath(stored).is_absolute()
            )
            return PureWindowsPath(stored).name if foreign else stored
        resolved, root = _resolved(Path(stored)), _resolved(self.workspaces_root)
        if not resolved.is_relative_to(root):
            return PureWindowsPath(stored).name
        relative = os.path.relpath(resolved, _resolved(self.workspace_dir))
        return Path(relative).as_posix()

    def census_from_client(self, sent: str, known: Sequence[str]) -> str:
        """The value to store for a census path a client sent.

        A path shown for one of the ``known`` stored values gets that value
        back unchanged, so saving an untouched config leaves it as it was. Any
        other path, relative to the workspace or absolute (older clients),
        must resolve inside the workspace folder and is stored resolved
        (#1349). A blank path is kept as sent.

        Raises:
            CensusOutsideWorkspaceError: The path resolves outside the
                workspace folder.
            PathGuardError: The path holds a null byte, or a *, ? or [ below
                the workspace folder.
        """
        if not sent.strip():
            return sent
        for stored in known:
            if self.census_for_client(stored) == sent:
                return stored
        if "\x00" in sent:
            raise PathGuardError("The census path is not valid")
        try:
            resolved = validate_file_path(self.workspace_dir / sent, self.workspace_dir)
        except SQLSecurityError as exc:
            raise CensusOutsideWorkspaceError() from exc
        below = resolved.relative_to(_resolved(self.workspace_dir))
        if has_glob_character(str(below)):
            raise PathGuardError(f"Invalid census path: {GLOB_CHARACTER_MESSAGE}")
        return str(resolved)

    def config_for_client(self, config: Mapping[str, Any]) -> dict[str, Any]:
        """``config`` with its census paths shown relative to the workspace."""
        return map_census_paths(config, self.census_for_client)

    def config_from_client(
        self, config: Mapping[str, Any], *stored: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        """``config`` from a client with its census paths as they are stored.

        ``stored`` are the configs the client's copy was shown from: the saved
        one first, then, for a scenario, the workspace's.
        """
        known = [path for saved in stored if saved for path in _census_paths(saved)]
        return map_census_paths(
            config, lambda sent: self.census_from_client(sent, known)
        )


def workspace_paths(storage: WorkspaceStorage, workspace_id: str) -> WorkspacePaths:
    """:class:`WorkspacePaths` for ``workspace_id`` in ``storage``."""
    return WorkspacePaths(
        workspace_dir=storage._workspace_path(workspace_id),
        workspaces_root=Path(storage.workspaces_root),
    )


def scenario_for_client(storage: WorkspaceStorage, scenario: Scenario) -> Scenario:
    """``scenario`` with the census path in its overrides shown to clients."""
    paths = workspace_paths(storage, scenario.workspace_id)
    return scenario.model_copy(
        update={"config_overrides": paths.config_for_client(scenario.config_overrides)}
    )


def _census_paths(config: Mapping[str, Any]) -> list[str]:
    found: list[str] = []
    for section, key in CENSUS_PATH_KEYS:
        values = config.get(section)
        if isinstance(values, Mapping) and isinstance(values.get(key), str):
            found.append(values[key])
    return found


def map_census_paths(
    config: Mapping[str, Any], convert: Callable[[str], str]
) -> dict[str, Any]:
    """A copy of ``config`` with each census path passed through ``convert``."""
    mapped = dict(config)
    for section, key in CENSUS_PATH_KEYS:
        values = mapped.get(section)
        if isinstance(values, Mapping) and isinstance(values.get(key), str):
            mapped[section] = {**values, key: convert(values[key])}
    return mapped


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return path


def _standard_roots() -> tuple[tuple[Path, str], ...]:
    roots = [
        (get_settings().workspaces_root, "<workspaces>"),
        (PROJECT_ROOT, "<app>"),
        (Path(sys.prefix), "<python>"),
        (Path(sys.exec_prefix), "<python>"),
        (Path(sys.base_prefix), "<python>"),
        (Path(tempfile.gettempdir()), "<tmp>"),
    ]
    try:
        roots.append((Path.home(), "<home>"))
    except RuntimeError:  # no home directory for this user; nothing to relabel
        pass
    return tuple(roots)


@lru_cache(maxsize=64)
def _patterns(
    extra: tuple[tuple[Path, str], ...], standard: tuple[tuple[Path, str], ...]
) -> tuple[tuple[re.Pattern[str], str], ...]:
    """One pattern per directory spelling: callers' first, then longest first.

    A match must be the whole directory: not the start of a longer name
    (``/app`` in ``/app-old``) and not the tail of another path (``/tmp`` in
    ``/var/tmp`` or after a label already put in). A full stop that ends a
    sentence after the directory doesn't count as part of a name.
    """
    flags = re.IGNORECASE if os.name == "nt" else 0
    return tuple(
        (
            re.compile(
                r"(?<![\w.>-])" + re.escape(spelling) + r"(?![\w-]|\.\w)", flags
            ),
            label,
        )
        for group in (extra, standard)
        for spelling, label in sorted(
            _spellings(group).items(), key=lambda item: len(item[0]), reverse=True
        )
    )


def _spellings(roots: Iterable[tuple[Path, str]]) -> dict[str, str]:
    """Each directory as written, resolved, with forward slashes, and with
    backslashes doubled, as Windows paths appear in an ``OSError`` message."""
    found: dict[str, str] = {}
    for path, label in roots:
        for variant in (path, _resolved(path)):
            text = str(variant)
            for spelling in (text, variant.as_posix(), text.replace("\\", "\\\\")):
                if len(spelling) >= _MIN_ROOT_LENGTH and Path(spelling).is_absolute():
                    found.setdefault(spelling, label)
    return found
