"""Project-specific file scope isolation foundation.

The base directory must originate from trusted deployment
configuration. Project identities must originate from authorized,
server-loaded records.

These checks do not establish race-resistant file opening,
immutable file content, or authorization to create history.
"""

import stat
from pathlib import Path
from uuid import UUID

from app.services.discovery_scope_verification import (
    FileScopeBinding,
    FileScopeEvidence,
    inspect_file_scope,
)
from app.services.file_source_registration import (
    validate_registered_file_name,
)


class ProjectFileScopeError(ValueError):
    """A project file scope could not be safely established."""


def _require_directory(path: Path) -> Path:
    """Require an existing canonical directory without aliases."""

    if not path.is_absolute() or ".." in path.parts:
        raise ProjectFileScopeError(
            "Invalid project file directory."
        )

    try:
        metadata = path.lstat()

        if not stat.S_ISDIR(metadata.st_mode):
            raise ProjectFileScopeError(
                "Invalid project file directory."
            )

        resolved = path.resolve(strict=True)

        if resolved != path:
            raise ProjectFileScopeError(
                "Directory aliases are not supported."
            )

        return resolved

    except (OSError, RuntimeError):
        raise ProjectFileScopeError(
            "Project file directory is unavailable."
        ) from None


def resolve_project_file_root(
    base_root: Path,
    project_id: UUID,
) -> Path:
    """Resolve the directory assigned to a trusted project UUID.

    No directory is created by this function.
    """

    if not isinstance(project_id, UUID):
        raise ProjectFileScopeError(
            "Invalid project identity."
        )

    if not isinstance(base_root, Path):
        raise ProjectFileScopeError(
            "Invalid project file directory."
        )

    root = _require_directory(base_root)

    project_root = _require_directory(
        root / str(project_id)
    )

    if project_root.parent != root:
        raise ProjectFileScopeError(
            "Project directory is outside its approved root."
        )

    return project_root


def inspect_project_file_scope(
    base_root: Path,
    binding: FileScopeBinding,
    requested_file_name: str,
) -> FileScopeEvidence:
    """Inspect a registered file within its assigned project.

    The caller must authorize access and construct the binding
    from trusted server-side records.

    This function performs metadata inspection only.
    """

    if not isinstance(binding, FileScopeBinding):
        raise ProjectFileScopeError(
            "Invalid file registration binding."
        )

    if not isinstance(binding.data_source_id, UUID):
        raise ProjectFileScopeError(
            "Invalid data source identity."
        )

    try:
        validate_registered_file_name(
            binding.registered_file_name,
            binding.source_type,
        )

        validate_registered_file_name(
            requested_file_name,
            binding.source_type,
        )

    except (ValueError, UnicodeError):
        raise ProjectFileScopeError(
            "Invalid registered file name."
        ) from None

    if requested_file_name != binding.registered_file_name:
        raise ProjectFileScopeError(
            "Requested file does not match registration."
        )

    project_root = resolve_project_file_root(
        base_root,
        binding.project_id,
    )

    candidate = project_root / requested_file_name

    try:
        before = candidate.lstat()

        if not stat.S_ISREG(before.st_mode):
            raise ProjectFileScopeError(
                "Registered source must be a regular file."
            )

        if before.st_nlink != 1:
            raise ProjectFileScopeError(
                "Hard-linked source files are not supported."
            )

        evidence = inspect_file_scope(
            project_root,
            binding,
            requested_file_name,
        )

        after = candidate.lstat()

        if (
            not stat.S_ISREG(after.st_mode)
            or after.st_nlink != 1
            or evidence.resolved_path != candidate
        ):
            raise ProjectFileScopeError(
                "Registered file identity changed."
            )

        before_identity = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )

        after_identity = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )

        evidence_identity = (
            evidence.device,
            evidence.inode,
            evidence.size,
            evidence.modified_ns,
            evidence.changed_ns,
        )

        if not (
            before_identity
            == evidence_identity
            == after_identity
        ):
            raise ProjectFileScopeError(
                "Registered file identity changed."
            )

        if resolve_project_file_root(
            base_root,
            binding.project_id,
        ) != project_root:
            raise ProjectFileScopeError(
                "Project directory identity changed."
            )

        return evidence

    except ProjectFileScopeError:
        raise

    except (OSError, ValueError, RuntimeError):
        raise ProjectFileScopeError(
            "Registered file scope could not be verified."
        ) from None
