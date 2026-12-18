"""File discovery scope verification foundation.

Internal use only. File bindings must originate from trusted
server-side configuration, never directly from API requests.

File consistency evidence alone does not prove complete
metadata discovery or authorize historical snapshot creation.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID


SUPPORTED_SUFFIXES = {
    "csv": ".csv",
    "excel": ".xlsx",
}


@dataclass(frozen=True)
class FileScopeBinding:
    project_id: UUID
    data_source_id: UUID
    source_type: str
    registered_file_name: str


@dataclass(frozen=True)
class FileScopeEvidence:
    scope_id: str
    resolved_path: Path
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int


def _validate_file_name(name: str) -> None:
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or any(char in name for char in ("/", "\\", ":", "\x00"))
        or name != name.strip()
        or name.endswith(".")
    ):
        raise ValueError("Invalid registered file name.")


def inspect_file_scope(
    approved_root: Path,
    binding: FileScopeBinding,
    requested_file_name: str,
) -> FileScopeEvidence:
    """Inspect a file against a trusted registration.

    This function does not read source rows, persist evidence,
    connect to a database, or authorize snapshot creation.
    """

    if not isinstance(binding.project_id, UUID):
        raise ValueError("Invalid project identity.")

    if not isinstance(binding.data_source_id, UUID):
        raise ValueError("Invalid data source identity.")

    suffix = SUPPORTED_SUFFIXES.get(binding.source_type)

    if suffix is None:
        raise ValueError("Unsupported file source type.")

    _validate_file_name(binding.registered_file_name)
    _validate_file_name(requested_file_name)

    if requested_file_name != binding.registered_file_name:
        raise ValueError("Requested file does not match registration.")

    if Path(requested_file_name).suffix.lower() != suffix:
        raise ValueError("File type does not match registration.")

    root = approved_root.resolve(strict=True)

    if not root.is_dir():
        raise ValueError("Invalid approved file directory.")

    candidate = root / requested_file_name
    resolved = candidate.resolve(strict=True)

    if resolved.parent != root:
        raise ValueError("File is outside its approved directory.")

    if candidate.is_symlink() or resolved != candidate:
        raise ValueError("File aliases are not supported.")

    if not resolved.is_file():
        raise ValueError("Registered source must be a regular file.")

    metadata = resolved.stat()

    identity = {
        "version": 1,
        "project_id": str(binding.project_id),
        "data_source_id": str(binding.data_source_id),
        "source_type": binding.source_type,
        "registered_file_name": binding.registered_file_name,
        "approved_root": str(root),
    }

    encoded = json.dumps(
        identity,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")

    scope_id = "file:v1:" + hashlib.sha256(encoded).hexdigest()

    return FileScopeEvidence(
        scope_id=scope_id,
        resolved_path=resolved,
        device=metadata.st_dev,
        inode=metadata.st_ino,
        size=metadata.st_size,
        modified_ns=metadata.st_mtime_ns,
        changed_ns=metadata.st_ctime_ns,
    )


def file_evidence_matches(
    before: FileScopeEvidence,
    after: FileScopeEvidence,
) -> bool:
    """Detect observable file changes between inspections.

    Matching evidence is not proof of an immutable read.
    """

    return before == after
