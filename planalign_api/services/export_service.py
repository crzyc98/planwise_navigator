"""Export and import service for workspace backup functionality.

This service handles:
- Creating 7z archives of workspaces with manifests
- Extracting and validating workspace archives
- Managing bulk export/import operations with progress tracking
"""

import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

import py7zr

from ..config import APISettings, get_settings
from ..models.export import (
    BulkExportStatus,
    BulkImportStatus,
    BulkOperationStatus,
    ConflictResolution,
    ExportManifest,
    ExportResult,
    ExportStatus,
    ImportConflict,
    ImportResponse,
    ImportStatus,
    ImportValidationResponse,
    ManifestContents,
)
from .bulk_export_store import (
    BULK_EXPORT_MAX_AGE_SECONDS,
    BulkExportStore,
    DeleteOutcome,
)
from .import_service import sanitize_parquet_index
from .imported_workspace import prepare_imported_workspace
from .path_guard import PathGuardError, ProtectedPathError
from .workspace_files import iter_workspace_files
from ..storage.workspace_storage import WorkspaceStorage

logger = logging.getLogger(__name__)

# Get app version from _version module
try:
    from _version import __version__ as APP_VERSION
except ImportError:
    APP_VERSION = "1.0.0"

# Maximum import file size: 1GB
MAX_IMPORT_SIZE_BYTES = 1 * 1024 * 1024 * 1024

# Current manifest schema version
MANIFEST_VERSION = "1.0"

# Clients get this; the exception itself, which can name server paths, is logged.
EXPORT_FAILED_MESSAGE = "The export failed. See the server log for details."

# Private temporary directory prefix for single exports. Bulk exports live in
# BulkExportStore (bulk_export_store.py).
SINGLE_EXPORT_DIR_PREFIX = "planalign_export_"


def normalize_extracted_permissions(root: Path) -> None:
    """Normalize POSIX permissions on an extracted archive tree.

    Sets directories to ``0o700`` and regular files to ``0o600``, dropping any
    setuid/setgid/sticky and group/other bits carried by archive metadata.
    No-op on Windows.
    """
    if os.name != "posix":
        return
    if root.is_dir() and not root.is_symlink():
        os.chmod(root, 0o700)
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        for dirname in list(dirnames):
            subdir = current / dirname
            if subdir.is_symlink():
                dirnames.remove(dirname)
                continue
            os.chmod(subdir, 0o700)
        for filename in filenames:
            file_path = current / filename
            if file_path.is_symlink():
                continue
            os.chmod(file_path, 0o600)


def _scenario_name(scenario_json: Path) -> str:
    """The scenario's name from its ``scenario.json``, else its folder name."""
    with open(scenario_json) as f:
        scenario_data = json.load(f)
    return str(scenario_data.get("name", scenario_json.parent.name))


class ExportWorkspaceNotFoundError(ValueError):
    """Raised when a requested workspace does not exist."""


class ExportWorkspaceRunningError(ValueError):
    """Raised when export is blocked by an active workspace simulation."""


@dataclass(frozen=True)
class _ArchiveLimits:
    """Bounds on unpacked workspace import archive size and entry count."""

    max_unpacked_bytes: int
    max_member_bytes: int
    max_member_count: int


def _archive_limits(settings: APISettings) -> _ArchiveLimits:
    """Build archive extraction limits from API settings."""
    return _ArchiveLimits(
        max_unpacked_bytes=settings.import_max_unpacked_bytes,
        max_member_bytes=settings.import_max_member_bytes,
        max_member_count=settings.import_max_member_count,
    )


def _format_byte_limit(limit_bytes: int) -> str:
    """Format a byte cap cleanly for client-facing validation messages."""
    gib = 1024 * 1024 * 1024
    mib = 1024 * 1024
    if limit_bytes >= gib and limit_bytes % gib == 0:
        return f"{limit_bytes // gib} GB"
    if limit_bytes >= mib:
        return f"{limit_bytes / mib:.1f} MB"
    return f"{limit_bytes} bytes"


def _validate_archive_member_path(name: str, output_root: Optional[Path]) -> None:
    """Reject absolute paths, drive prefixes, and parent-directory traversal."""
    if not name or "\x00" in name:
        raise ValueError("Archive contains an empty or invalid member path")
    if (
        name.startswith(("/", "\\"))
        or PurePosixPath(name).is_absolute()
        or PureWindowsPath(name).is_absolute()
        or bool(PureWindowsPath(name).drive)
    ):
        raise ValueError(f"Archive contains disallowed absolute path: {name!r}")
    normalized = name.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if any(part == ".." for part in parts):
        raise ValueError(f"Archive contains disallowed parent traversal: {name!r}")
    if output_root is not None:
        destination = (output_root / PurePosixPath(*parts)).resolve()
        if not destination.is_relative_to(output_root):
            raise ValueError(f"Archive member escapes target directory: {name!r}")


def _validate_archive_member_entry(
    member: Any,
    output_root: Optional[Path],
    limits: _ArchiveLimits,
) -> int:
    """Validate one archive member's path, type, and declared unpacked size."""
    _validate_archive_member_path(member.filename, output_root)
    st_fmt = getattr(member, "st_fmt", None)
    is_special_fmt = st_fmt is not None and st_fmt not in (
        stat.S_IFREG,
        stat.S_IFDIR,
    )
    if (
        member.is_symlink
        or getattr(member, "is_junction", False)
        or getattr(member, "is_socket", False)
        or is_special_fmt
        or not (member.is_file or member.is_directory)
    ):
        raise ValueError(
            f"Archive contains disallowed link or special entry: {member.filename!r}"
        )

    member_size = getattr(member, "uncompressed", 0)
    if (
        not isinstance(member_size, int)
        or isinstance(member_size, bool)
        or member_size < 0
    ):
        raise ValueError("Archive contains an entry with an invalid declared size")
    if member_size > limits.max_member_bytes:
        raise ValueError(
            "Archive entry exceeds maximum unpacked file size "
            f"({_format_byte_limit(limits.max_member_bytes)})"
        )
    return member_size


def _validate_archive_members(
    archive: py7zr.SevenZipFile,
    output_root: Optional[Path] = None,
    *,
    limits: Optional[_ArchiveLimits] = None,
) -> None:
    """Reject archive members with unsafe paths, special types, or excessive size."""
    active_limits = limits or _archive_limits(get_settings())
    member_count = len(archive.files)
    if member_count > active_limits.max_member_count:
        raise ValueError(
            f"Archive contains too many entries ({member_count} exceeds limit of "
            f"{active_limits.max_member_count})"
        )

    total_unpacked = 0
    for member in archive.files:
        total_unpacked += _validate_archive_member_entry(
            member, output_root, active_limits
        )
        if total_unpacked > active_limits.max_unpacked_bytes:
            raise ValueError(
                "Archive unpacked size exceeds maximum allowed "
                f"({_format_byte_limit(active_limits.max_unpacked_bytes)})"
            )


class ExportService:
    """Service for exporting and importing workspaces."""

    def __init__(
        self, storage: WorkspaceStorage, settings: Optional[APISettings] = None
    ):
        """Initialize export service.

        Args:
            storage: WorkspaceStorage instance for workspace operations
        """
        self.storage = storage
        self.settings = settings or get_settings()
        self.bulk_exports = BulkExportStore()
        self._bulk_import_operations: Dict[str, BulkImportStatus] = {}
        self._bulk_import_created_at: Dict[str, datetime] = {}
        self._bulk_import_terminal_at: Dict[str, datetime] = {}

    def _prune_bulk_import_operations(self, now: Optional[datetime] = None) -> None:
        """Remove expired/old terminal imports while retaining active imports."""
        current_time = now or datetime.now(timezone.utc)
        terminal = [
            (operation_id, operation)
            for operation_id, operation in self._bulk_import_operations.items()
            if operation.status
            in {BulkOperationStatus.COMPLETED, BulkOperationStatus.FAILED}
        ]
        expired = [
            operation_id
            for operation_id, _ in terminal
            if (
                current_time
                - self._bulk_import_terminal_at.get(
                    operation_id, self._bulk_import_created_at[operation_id]
                )
            ).total_seconds()
            >= self.settings.bulk_import_operation_ttl_seconds
        ]
        for operation_id in expired:
            self._bulk_import_operations.pop(operation_id, None)
            self._bulk_import_created_at.pop(operation_id, None)
            self._bulk_import_terminal_at.pop(operation_id, None)

        remaining_terminal = [
            operation_id
            for operation_id, operation in self._bulk_import_operations.items()
            if operation.status
            in {BulkOperationStatus.COMPLETED, BulkOperationStatus.FAILED}
        ]
        excess = (
            len(remaining_terminal) - self.settings.bulk_import_operation_max_entries
        )
        if excess > 0:
            remaining_terminal.sort(
                key=lambda operation_id: self._bulk_import_terminal_at.get(
                    operation_id, self._bulk_import_created_at[operation_id]
                )
            )
            for operation_id in remaining_terminal[:excess]:
                self._bulk_import_operations.pop(operation_id, None)
                self._bulk_import_created_at.pop(operation_id, None)
                self._bulk_import_terminal_at.pop(operation_id, None)

    # ==================== Manifest Operations ====================

    def create_manifest(
        self,
        workspace_id: str,
        workspace_name: str,
        workspace_path: Path,
    ) -> ExportManifest:
        """Create export manifest for a workspace.

        Args:
            workspace_id: UUID of the workspace
            workspace_name: Human-readable workspace name
            workspace_path: Path to workspace directory

        Returns:
            ExportManifest with inventory of workspace contents
        """
        files = list(iter_workspace_files(workspace_path))
        file_count = len(files)
        total_size = sum(file_path.stat().st_size for file_path in files)
        # Scenario names and the checksum come from the files the archive
        # holds, so the manifest never describes anything left out of it.
        scenarios_path = workspace_path / "scenarios"
        scenarios = [
            _scenario_name(file_path)
            for file_path in files
            if file_path.name == "scenario.json"
            and file_path.parent.parent == scenarios_path
        ]
        workspace_json_path = workspace_path / "workspace.json"
        checksum = ""
        if workspace_json_path in files:
            checksum = hashlib.sha256(workspace_json_path.read_bytes()).hexdigest()

        contents = ManifestContents(
            scenario_count=len(scenarios),
            scenarios=scenarios,
            file_count=file_count,
            total_size_bytes=total_size,
            checksum_sha256=checksum,
        )

        return ExportManifest(
            version=MANIFEST_VERSION,
            export_date=datetime.now(timezone.utc),
            app_version=APP_VERSION,
            workspace_id=workspace_id,
            workspace_name=workspace_name,
            contents=contents,
        )

    # ==================== Archive Operations ====================

    def create_archive(
        self,
        workspace_path: Path,
        manifest: ExportManifest,
        output_path: Path,
    ) -> int:
        """Create 7z archive of workspace with manifest.

        Args:
            workspace_path: Path to workspace directory
            manifest: Export manifest to include
            output_path: Path for output archive file

        Returns:
            Size of created archive in bytes
        """
        # Create temp directory for staging
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            # Write manifest to temp directory
            manifest_path = temp_path / "manifest.json"
            with open(manifest_path, "w") as f:
                json.dump(manifest.model_dump(mode="json"), f, indent=2, default=str)

            # Create archive
            with py7zr.SevenZipFile(output_path, "w") as archive:
                # Add manifest
                archive.write(manifest_path, "manifest.json")

                # Add all workspace files
                for file_path in iter_workspace_files(workspace_path):
                    rel_path = file_path.relative_to(workspace_path)
                    archive.write(file_path, str(rel_path))

        return output_path.stat().st_size

    def extract_archive(
        self,
        archive_path: Path,
        output_path: Path,
    ) -> ExportManifest:
        """Extract 7z archive and return manifest.

        Args:
            archive_path: Path to 7z archive
            output_path: Directory to extract to

        Returns:
            Parsed ExportManifest from archive

        Raises:
            ValueError: If archive is invalid or missing manifest
        """
        resolved_output = output_path.resolve()
        limits = _archive_limits(self.settings)

        with py7zr.SevenZipFile(archive_path, "r") as archive:
            _validate_archive_members(archive, resolved_output, limits=limits)
            # py7zr writes at most each member's declared size, so the check
            # above bounds what extraction can put on disk.
            output_path.mkdir(parents=True, exist_ok=True)
            archive.extractall(path=output_path)

        normalize_extracted_permissions(output_path)

        for extracted in output_path.rglob("*"):
            if extracted.is_symlink():
                raise ValueError(
                    f"Archive contains disallowed symbolic link: {extracted.name!r}"
                )

        # Read and parse manifest
        manifest_path = output_path / "manifest.json"
        if not manifest_path.exists():
            raise ValueError("Archive does not contain manifest.json")

        with open(manifest_path) as f:
            manifest_data = json.load(f)

        return ExportManifest(**manifest_data)

    def validate_archive(
        self,
        archive_path: Path,
        file_size: int,
    ) -> ImportValidationResponse:
        """Validate an archive before import.

        Args:
            archive_path: Path to 7z archive file
            file_size: Size of the file in bytes

        Returns:
            ImportValidationResponse with validation results
        """
        errors: List[str] = []
        warnings: List[str] = []

        # Check file size
        if file_size > MAX_IMPORT_SIZE_BYTES:
            errors.append(
                f"File size ({file_size / (1024*1024):.1f} MB) exceeds maximum allowed (1 GB)"
            )
            return ImportValidationResponse(
                valid=False, errors=errors, warnings=warnings
            )

        try:
            manifest = self._extract_and_validate_manifest(archive_path, errors)
            if manifest is None:
                return ImportValidationResponse(
                    valid=False, errors=errors, warnings=warnings
                )

            # Check version compatibility
            if manifest.version > MANIFEST_VERSION:
                warnings.append(
                    f"Archive was created with a newer version ({manifest.version}) "
                    f"than current ({MANIFEST_VERSION}). Some features may not import correctly."
                )

            conflict = self._check_name_conflicts(manifest.workspace_name)

        except Exception:
            logger.exception("Error validating archive")
            errors.append("The archive could not be validated")
            return ImportValidationResponse(
                valid=False, errors=errors, warnings=warnings
            )

        return ImportValidationResponse(
            valid=len(errors) == 0,
            manifest=manifest,
            conflict=conflict,
            warnings=warnings,
            errors=errors,
        )

    def _extract_and_validate_manifest(
        self,
        archive_path: Path,
        errors: List[str],
    ) -> Optional[ExportManifest]:
        """Extract manifest from archive and validate its format.

        Args:
            archive_path: Path to 7z archive file
            errors: List to append error messages to

        Returns:
            Parsed ExportManifest, or None if extraction/validation failed
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            resolved_temp = temp_path.resolve()
            limits = _archive_limits(self.settings)

            try:
                with py7zr.SevenZipFile(archive_path, "r") as archive:
                    _validate_archive_members(archive, resolved_temp, limits=limits)
                    archive.extract(path=temp_path, targets=["manifest.json"])
            except py7zr.exceptions.Bad7zFile:
                errors.append("Invalid or corrupted 7z archive")
                return None
            except ValueError as exc:
                errors.append(str(exc))
                return None

            normalize_extracted_permissions(temp_path)

            manifest_path = temp_path / "manifest.json"
            if not manifest_path.exists():
                errors.append("Archive does not contain manifest.json")
                return None

            with open(manifest_path) as f:
                manifest_data = json.load(f)

            try:
                return ExportManifest(**manifest_data)
            except Exception:
                logger.exception("Invalid manifest in workspace archive")
                errors.append("Invalid manifest format")
                return None

    def _check_name_conflicts(
        self,
        workspace_name: str,
    ) -> Optional[ImportConflict]:
        """Check if a workspace name conflicts with existing workspaces.

        Args:
            workspace_name: Name to check for conflicts

        Returns:
            ImportConflict if a conflict exists, None otherwise
        """
        existing_workspaces = self.storage.list_workspaces()
        for ws in existing_workspaces:
            if ws.name.lower() == workspace_name.lower():
                return ImportConflict(
                    existing_workspace_id=ws.id,
                    existing_workspace_name=ws.name,
                    suggested_name=self._generate_unique_name(
                        workspace_name, existing_workspaces
                    ),
                )
        return None

    def _generate_unique_name(
        self, base_name: str, existing_workspaces: List[Any]
    ) -> str:
        """Generate a unique workspace name by appending (N).

        Args:
            base_name: Original workspace name
            existing_workspaces: List of existing workspace summaries

        Returns:
            Unique name like "name (2)"
        """
        existing_names = {ws.name.lower() for ws in existing_workspaces}
        counter = 2
        while True:
            new_name = f"{base_name} ({counter})"
            if new_name.lower() not in existing_names:
                return new_name
            counter += 1

    # ==================== Single Export/Import ====================

    def export_workspace(
        self,
        workspace_id: str,
        output_dir: Optional[Path] = None,
    ) -> Tuple[Path, ExportResult]:
        """Export a single workspace to a 7z archive.

        Args:
            workspace_id: UUID of workspace to export
            output_dir: Directory to save archive (uses temp if None)

        Returns:
            Tuple of (archive_path, ExportResult)

        Raises:
            ExportWorkspaceNotFoundError: If workspace does not exist.
            ExportWorkspaceRunningError: If a simulation is active.
        """
        # Get workspace
        workspace = self.storage.get_workspace(workspace_id)
        if workspace is None:
            raise ExportWorkspaceNotFoundError("Workspace not found")

        workspace_path = Path(workspace.storage_path)
        workspace_name = workspace.name

        # Check for active simulation
        if self.storage.is_simulation_running(workspace_id):
            raise ExportWorkspaceRunningError(
                "Cannot export workspace while simulation is running"
            )

        # Generate archive filename
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        # Sanitize workspace name for filename
        safe_name = "".join(
            c if c.isalnum() or c in " -_" else "_" for c in workspace_name
        )
        safe_name = safe_name.strip().replace(" ", "_")
        filename = f"{safe_name}_{timestamp}.7z"

        # Determine output path
        created_temp_dir: Optional[Path] = None
        if output_dir is None:
            created_temp_dir = Path(tempfile.mkdtemp(prefix=SINGLE_EXPORT_DIR_PREFIX))
            output_dir = created_temp_dir
        else:
            output_dir.mkdir(parents=True, exist_ok=True)
        archive_path = output_dir / filename

        try:
            # Create manifest
            manifest = self.create_manifest(
                workspace_id, workspace_name, workspace_path
            )

            # Create archive
            archive_size = self.create_archive(workspace_path, manifest, archive_path)

            logger.info(
                f"Exported workspace '{workspace_name}' to {archive_path} ({archive_size} bytes)"
            )

            return archive_path, ExportResult(
                workspace_id=workspace_id,
                workspace_name=workspace_name,
                filename=filename,
                size_bytes=archive_size,
                status=ExportStatus.SUCCESS,
            )

        except Exception:
            logger.exception(f"Failed to export workspace {workspace_id}")
            # Clean up partial archive (and private temp dir if we created it)
            if created_temp_dir is not None:
                shutil.rmtree(created_temp_dir, ignore_errors=True)
            elif archive_path.exists():
                archive_path.unlink()
            return archive_path, ExportResult(
                workspace_id=workspace_id,
                workspace_name=workspace_name,
                status=ExportStatus.FAILED,
                error=EXPORT_FAILED_MESSAGE,
            )

    def import_workspace(
        self,
        archive_path: Path,
        conflict_resolution: Optional[ConflictResolution] = None,
        new_name: Optional[str] = None,
    ) -> ImportResponse:
        """Import a workspace from a 7z archive.

        Args:
            archive_path: Path to 7z archive file
            conflict_resolution: How to handle name conflicts
            new_name: Custom name if conflict_resolution=rename

        Returns:
            ImportResponse with import results

        Raises:
            ValueError: If archive is invalid or conflict not resolved
        """
        warnings: List[str] = []

        # Validate archive first
        validation = self.validate_archive(archive_path, archive_path.stat().st_size)
        if not validation.valid:
            raise ValueError(f"Invalid archive: {'; '.join(validation.errors)}")

        manifest = validation.manifest
        assert manifest is not None  # Guaranteed by valid=True

        warnings.extend(validation.warnings)

        # Resolve name conflict
        final_name, replaced_id = self._resolve_conflict(
            manifest.workspace_name, validation.conflict, conflict_resolution, new_name
        )

        # The workspace being replaced is only removed once its replacement
        # exists, so a bad archive never costs the user their workspace.
        response = self._create_workspace_from_archive(
            archive_path, final_name, warnings
        )
        if replaced_id is not None:
            self._delete_replaced_workspace(replaced_id, response)
        return response

    def _delete_replaced_workspace(
        self, replaced_id: str, response: ImportResponse
    ) -> None:
        """Delete the workspace the import replaces.

        A refusal (raised before anything is removed) undoes the import. A
        failure part-way through (a locked file, say) keeps the new workspace
        and names the old one, which may be partly removed, in a warning.
        """
        try:
            self.storage.delete_workspace(replaced_id)
        except (PathGuardError, ProtectedPathError) as exc:
            shutil.rmtree(
                self.storage._workspace_path(response.workspace_id),
                ignore_errors=True,
            )
            raise ValueError(
                f"Existing workspace '{replaced_id}' cannot be replaced safely: {exc}"
            ) from exc
        except OSError as exc:
            logger.warning(
                "Could not remove replaced workspace %s: %s", replaced_id, exc
            )
            leftover = f"{response.name} (not fully replaced)"
            renamed = self._rename_leftover(replaced_id, leftover)
            response.warnings.append(
                f"The previous workspace '{replaced_id}' could not be fully removed "
                + (f"and is now named '{leftover}'; " if renamed else "; ")
                + "delete it by hand"
            )
            response.status = ImportStatus.PARTIAL

    def _rename_leftover(self, workspace_id: str, name: str) -> bool:
        """Rename a part-removed workspace so a later Replace cannot pick it."""
        try:
            return self.storage.update_workspace(workspace_id, name=name) is not None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning(
                "Could not rename leftover workspace %s: %s", workspace_id, exc
            )
            return False

    def _resolve_conflict(
        self,
        workspace_name: str,
        conflict: Optional[ImportConflict],
        conflict_resolution: Optional[ConflictResolution],
        new_name: Optional[str],
    ) -> Tuple[str, Optional[str]]:
        """Resolve a workspace name conflict.

        Args:
            workspace_name: Original workspace name from manifest
            conflict: Detected conflict, if any
            conflict_resolution: How to handle the conflict
            new_name: Custom name if renaming

        Returns:
            Final workspace name to use, and the id of the workspace to
            delete once the import succeeds (replace only)

        Raises:
            ValueError: If conflict exists but no resolution specified
        """
        if not conflict:
            return workspace_name, None

        if conflict_resolution == ConflictResolution.RENAME:
            return new_name or conflict.suggested_name, None

        if conflict_resolution == ConflictResolution.REPLACE:
            return workspace_name, conflict.existing_workspace_id

        raise ValueError(
            f"Workspace name '{workspace_name}' already exists. "
            f"Specify conflict_resolution: 'rename' or 'replace'"
        )

    def _create_workspace_from_archive(
        self,
        archive_path: Path,
        final_name: str,
        warnings: List[str],
    ) -> ImportResponse:
        """Extract archive and create a new workspace from its contents.

        Args:
            archive_path: Path to 7z archive file
            final_name: Name to assign to the new workspace
            warnings: List to append warning messages to

        Returns:
            ImportResponse with import results
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)

            # Extract archive
            extracted_manifest = self.extract_archive(archive_path, temp_path)

            # Validate checksum
            workspace_json_path = temp_path / "workspace.json"
            if workspace_json_path.is_file() and not workspace_json_path.is_symlink():
                with open(workspace_json_path, "rb") as f:
                    actual_checksum = hashlib.sha256(f.read()).hexdigest()
                if actual_checksum != extracted_manifest.contents.checksum_sha256:
                    warnings.append(
                        "Workspace checksum mismatch - file may have been modified"
                    )

            # Create new workspace
            new_workspace_id = str(uuid.uuid4())
            new_workspace_path = self.storage._workspace_path(new_workspace_id)
            (temp_path / "manifest.json").unlink(missing_ok=True)
            prepare_imported_workspace(
                temp_path, new_workspace_path, new_workspace_id, final_name, warnings
            )
            shutil.copytree(temp_path, new_workspace_path)
            try:
                normalize_extracted_permissions(new_workspace_path)
                # Keep imported file records inside the new workspace
                dropped_records = sanitize_parquet_index(
                    new_workspace_path, new_workspace_id
                )
            except BaseException:
                shutil.rmtree(new_workspace_path, ignore_errors=True)
                raise
            if dropped_records > 0:
                warnings.append(
                    f"Skipped {dropped_records} imported file record(s) outside the workspace"
                )

            # Count scenarios
            scenario_count = self._count_scenarios(new_workspace_path)

            logger.info(f"Imported workspace '{final_name}' as {new_workspace_id}")

            return ImportResponse(
                workspace_id=new_workspace_id,
                name=final_name,
                scenario_count=scenario_count,
                status=ImportStatus.SUCCESS if not warnings else ImportStatus.PARTIAL,
                warnings=warnings,
            )

    def _count_scenarios(self, workspace_path: Path) -> int:
        """Count valid scenarios in a workspace directory.

        Args:
            workspace_path: Path to workspace directory

        Returns:
            Number of valid scenario directories found
        """
        scenarios_path = workspace_path / "scenarios"
        if not scenarios_path.exists():
            return 0
        return sum(
            1
            for d in scenarios_path.iterdir()
            if d.is_dir() and (d / "scenario.json").exists()
        )

    # ==================== Bulk Operations ====================

    def prune_stale_bulk_exports(
        self, max_age_seconds: float = BULK_EXPORT_MAX_AGE_SECONDS
    ) -> None:
        """Remove expired bulk exports and leftover temp directories."""
        self.bulk_exports.prune(max_age_seconds)

    def start_bulk_export(self, workspace_ids: List[str]) -> BulkExportStatus:
        """Register a pending bulk export and return its status."""
        self.bulk_exports.prune()
        return self.bulk_exports.start(
            str(uuid.uuid4()),
            len(workspace_ids),
            max_running=self.settings.max_concurrent_bulk_exports,
        )

    def execute_bulk_export(
        self, operation_id: str, workspace_ids: List[str]
    ) -> Optional[BulkExportStatus]:
        """Export each workspace into the operation's private directory.

        Returns None when the export was removed while it ran (shutdown).
        The export is always marked finished, so it never keeps a slot.
        """
        cap = self.settings.bulk_export_max_retained_bytes
        try:
            export_dir = self.bulk_exports.begin(operation_id)
            succeeded = True
            for workspace_id in workspace_ids:
                result, archive = self._export_for_bulk(
                    operation_id, workspace_id, export_dir
                )
                succeeded = succeeded and result.status == ExportStatus.SUCCESS
                self.bulk_exports.add_result(operation_id, result, archive)
        except BaseException:
            self.bulk_exports.finish(operation_id, False, max_retained_bytes=cap)
            raise
        return self.bulk_exports.finish(operation_id, succeeded, max_retained_bytes=cap)

    def _export_for_bulk(
        self, operation_id: str, workspace_id: str, export_dir: Path
    ) -> Tuple[ExportResult, Optional[Path]]:
        workspace = None
        try:
            workspace = self.storage.get_workspace(workspace_id)
            if workspace:
                self.bulk_exports.set_current(operation_id, workspace.name)
            archive_path, result = self.export_workspace(workspace_id, export_dir)
        except Exception as exc:
            logger.exception(f"Failed to export workspace {workspace_id}")
            # These two say what the user can do and name no server path.
            expected = (ExportWorkspaceNotFoundError, ExportWorkspaceRunningError)
            return (
                ExportResult(
                    workspace_id=workspace_id,
                    workspace_name=workspace.name if workspace else "Unknown",
                    status=ExportStatus.FAILED,
                    error=(
                        str(exc) if isinstance(exc, expected) else EXPORT_FAILED_MESSAGE
                    ),
                ),
                None,
            )
        ok = result.status == ExportStatus.SUCCESS
        return result, archive_path if ok else None

    def get_bulk_export_status(self, operation_id: str) -> Optional[BulkExportStatus]:
        """A copy of a bulk export's status, or None if unknown or expired."""
        return self.bulk_exports.status(operation_id)

    def open_bulk_export_archive(
        self, operation_id: str, workspace_id: str
    ) -> Optional[Tuple[BinaryIO, str]]:
        """Open one workspace's archive for download, with its file name."""
        return self.bulk_exports.open_archive(operation_id, workspace_id)

    def delete_bulk_export(self, operation_id: str) -> DeleteOutcome:
        """Remove a finished bulk export's archives."""
        return self.bulk_exports.delete(operation_id)

    def clear_bulk_exports(self) -> None:
        """Remove every bulk export (shutdown)."""
        self.bulk_exports.clear()

    def start_bulk_import(self, file_count: int) -> BulkImportStatus:
        """Start a bulk import operation.

        Args:
            file_count: Number of files to import

        Returns:
            BulkImportStatus with operation ID for tracking
        """
        operation_id = str(uuid.uuid4())
        status = BulkImportStatus(
            operation_id=operation_id,
            status=BulkOperationStatus.PENDING,
            total=file_count,
            completed=0,
            results=[],
        )
        self._bulk_import_operations[operation_id] = status
        self._bulk_import_created_at[operation_id] = datetime.now(timezone.utc)
        self._prune_bulk_import_operations()
        return status

    def complete_bulk_import(self, operation_id: str) -> None:
        """Record terminal time so retention is measured after completion."""
        if operation_id in self._bulk_import_operations:
            self._bulk_import_terminal_at[operation_id] = datetime.now(timezone.utc)
            self._prune_bulk_import_operations()

    def get_bulk_import_status(self, operation_id: str) -> Optional[BulkImportStatus]:
        """Get status of a bulk import operation.

        Args:
            operation_id: Operation ID to check

        Returns:
            BulkImportStatus or None if not found
        """
        self._prune_bulk_import_operations()
        return self._bulk_import_operations.get(operation_id)
