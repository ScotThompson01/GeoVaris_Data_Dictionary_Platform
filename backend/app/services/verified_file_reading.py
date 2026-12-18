"""Bounded, read-only acquisition of registered project files.

Internal foundation only. Callers must authorize access and
construct bindings from trusted server-side records.

Captured bytes are immutable but observable filesystem checks
cannot prove a point-in-time snapshot against concurrent writers.

No database operations, source writes, persistent raw-data copies,
or historical snapshot activation are performed here.
"""

import io
import os
import stat
import sys
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from app.services.discovery_scope_verification import (
    FileScopeBinding,
    FileScopeEvidence,
    file_evidence_matches,
)
from app.services.project_file_scope import (
    inspect_project_file_scope,
)


DEFAULT_MAX_FILE_BYTES = 32 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024


class VerifiedFileReadError(ValueError):
    """A registered file could not be safely acquired."""


@dataclass(frozen=True)
class VerifiedFileContent:
    """Captured source content for independent internal readers."""

    evidence: FileScopeEvidence = field(repr=False)
    source_type: str
    file_name: str = field(repr=False)
    content: bytes = field(repr=False)

    @property
    def size(self) -> int:
        return len(self.content)

    def open_binary(self) -> io.BytesIO:
        """Return an independent stream over captured content."""

        return io.BytesIO(self.content)

    def open_csv_text(self) -> io.TextIOWrapper:
        """Return an independent UTF-8 CSV text stream."""

        if self.source_type != "csv":
            raise VerifiedFileReadError(
                "CSV content is required."
            )

        return io.TextIOWrapper(
            self.open_binary(),
            encoding="utf-8-sig",
            newline="",
        )


def _require_secure_open_support() -> None:
    """Fail closed where secure descriptor opening is unavailable."""

    required_flags = (
        "O_NOFOLLOW",
        "O_DIRECTORY",
        "O_NONBLOCK",
        "O_CLOEXEC",
    )

    if (
        sys.platform != "linux"
        or any(
            not hasattr(os, flag)
            for flag in required_flags
        )
        or os.open not in os.supports_dir_fd
    ):
        raise VerifiedFileReadError(
            "Secure file opening is unavailable."
        )


def _identity(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _evidence_identity(
    evidence: FileScopeEvidence,
) -> tuple[int, ...]:
    return (
        evidence.device,
        evidence.inode,
        evidence.size,
        evidence.modified_ns,
        evidence.changed_ns,
    )


def _require_regular_file(
    metadata: os.stat_result,
) -> None:
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
    ):
        raise VerifiedFileReadError(
            "Registered file identity is invalid."
        )


def _open_directory_chain(
    directory: Path,
    resources: ExitStack,
) -> int:
    """Open each directory component without following symlinks."""

    if (
        not directory.is_absolute()
        or directory.anchor != "/"
        or ".." in directory.parts
    ):
        raise VerifiedFileReadError(
            "Invalid project directory."
        )

    flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | os.O_CLOEXEC
    )

    descriptor = os.open("/", flags)
    resources.callback(os.close, descriptor)

    for component in directory.parts[1:]:
        descriptor = os.open(
            component,
            flags,
            dir_fd=descriptor,
        )

        resources.callback(os.close, descriptor)

    return descriptor


def _read_bounded(
    descriptor: int,
    max_bytes: int,
) -> bytes:
    """Read at most the configured limit plus one detection byte."""

    captured = bytearray()

    while True:
        remaining = max_bytes - len(captured)

        chunk = os.read(
            descriptor,
            min(READ_CHUNK_BYTES, remaining + 1),
        )

        if not chunk:
            break

        if len(chunk) > remaining:
            raise VerifiedFileReadError(
                "Registered file exceeds the acquisition limit."
            )

        captured.extend(chunk)

    return bytes(captured)


def acquire_verified_file(
    base_root: Path,
    binding: FileScopeBinding,
    requested_file_name: str,
    *,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> VerifiedFileContent:
    """Acquire bounded content from a trusted project registration."""

    if type(max_bytes) is not int or max_bytes < 1:
        raise VerifiedFileReadError(
            "Invalid file acquisition limit."
        )

    _require_secure_open_support()

    try:
        initial = inspect_project_file_scope(
            base_root,
            binding,
            requested_file_name,
        )

        if initial.size > max_bytes:
            raise VerifiedFileReadError(
                "Registered file exceeds the acquisition limit."
            )

        with ExitStack() as resources:
            directory = _open_directory_chain(
                initial.resolved_path.parent,
                resources,
            )

            directory_before = os.fstat(directory)

            descriptor = os.open(
                requested_file_name,
                (
                    os.O_RDONLY
                    | os.O_NOFOLLOW
                    | os.O_NONBLOCK
                    | os.O_CLOEXEC
                ),
                dir_fd=directory,
            )

            resources.callback(os.close, descriptor)

            before = os.fstat(descriptor)
            _require_regular_file(before)

            if _identity(before) != _evidence_identity(initial):
                raise VerifiedFileReadError(
                    "Registered file identity changed."
                )

            if before.st_size > max_bytes:
                raise VerifiedFileReadError(
                    "Registered file exceeds the acquisition limit."
                )

            content = _read_bounded(
                descriptor,
                max_bytes,
            )

            after = os.fstat(descriptor)
            _require_regular_file(after)

            if (
                _identity(before) != _identity(after)
                or len(content) != before.st_size
            ):
                raise VerifiedFileReadError(
                    "Registered file changed during acquisition."
                )

            final = inspect_project_file_scope(
                base_root,
                binding,
                requested_file_name,
            )

            if not file_evidence_matches(initial, final):
                raise VerifiedFileReadError(
                    "Registered file changed during acquisition."
                )

            final_directory = _open_directory_chain(
                final.resolved_path.parent,
                resources,
            )

            directory_after = os.fstat(final_directory)

            if (
                directory_before.st_dev,
                directory_before.st_ino,
            ) != (
                directory_after.st_dev,
                directory_after.st_ino,
            ):
                raise VerifiedFileReadError(
                    "Project directory identity changed."
                )

            last = os.fstat(descriptor)
            _require_regular_file(last)

            if _identity(last) != _identity(after):
                raise VerifiedFileReadError(
                    "Registered file changed during acquisition."
                )

            return VerifiedFileContent(
                evidence=final,
                source_type=binding.source_type,
                file_name=binding.registered_file_name,
                content=content,
            )

    except VerifiedFileReadError:
        raise

    except (OSError, ValueError, RuntimeError):
        raise VerifiedFileReadError(
            "Registered file could not be safely acquired."
        ) from None
