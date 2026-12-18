"""Bounded archive verification for captured Excel workbooks.

Internal security foundation only.

Archive members are inspected and decompressed in memory.
No files are extracted to disk.

Successful archive verification does not establish worksheet
completeness or authorize historical snapshot creation.
"""

import stat
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from zipfile import (
    ZIP_DEFLATED,
    ZIP_STORED,
    BadZipFile,
    ZipFile,
)

from app.services.verified_file_reading import (
    VerifiedFileContent,
)


DEFAULT_MAX_ARCHIVE_MEMBERS = 2048
DEFAULT_MAX_MEMBER_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_UNCOMPRESSED_BYTES = 128 * 1024 * 1024

ARCHIVE_READ_CHUNK_BYTES = 64 * 1024

REQUIRED_WORKBOOK_MEMBERS = frozenset({
    "[Content_Types].xml",
    "_rels/.rels",
    "xl/workbook.xml",
    "xl/_rels/workbook.xml.rels",
})


class ExcelArchiveSafetyError(ValueError):
    """Excel archive safety could not be verified."""


@dataclass(frozen=True)
class ExcelArchiveLimits:
    """Server-controlled archive resource limits."""

    max_members: int = DEFAULT_MAX_ARCHIVE_MEMBERS

    max_member_bytes: int = DEFAULT_MAX_MEMBER_BYTES

    max_uncompressed_bytes: int = (
        DEFAULT_MAX_UNCOMPRESSED_BYTES
    )

    def __post_init__(self) -> None:
        for value in (
            self.max_members,
            self.max_member_bytes,
            self.max_uncompressed_bytes,
        ):
            if type(value) is not int or value < 1:
                raise ExcelArchiveSafetyError(
                    "Invalid Excel archive resource limit."
                )


@dataclass(frozen=True)
class ExcelArchiveEvidence:
    """Aggregate archive verification evidence."""

    member_count: int
    uncompressed_bytes: int


def _validate_member_name(name: str) -> None:
    """Reject ambiguous and unsafe archive member paths."""

    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or ":" in name
        or any(
            ord(character) < 32
            or ord(character) == 127
            for character in name
        )
    ):
        raise ExcelArchiveSafetyError(
            "Excel archive contains an invalid member path."
        )

    normalized = name.rstrip("/")

    if not normalized:
        raise ExcelArchiveSafetyError(
            "Excel archive contains an invalid member path."
        )

    if any(
        part in {"", ".", ".."}
        for part in normalized.split("/")
    ):
        raise ExcelArchiveSafetyError(
            "Excel archive contains an invalid member path."
        )

    path = PurePosixPath(normalized)

    if path.is_absolute():
        raise ExcelArchiveSafetyError(
            "Excel archive contains an invalid member path."
        )


def verify_excel_archive(
    captured: VerifiedFileContent,
    *,
    limits: ExcelArchiveLimits = ExcelArchiveLimits(),
) -> ExcelArchiveEvidence:
    """Verify archive structure and bounded decompression."""

    if not isinstance(captured, VerifiedFileContent):
        raise ExcelArchiveSafetyError(
            "Verified file content is required."
        )

    if captured.source_type != "excel":
        raise ExcelArchiveSafetyError(
            "Excel content is required."
        )

    if not isinstance(limits, ExcelArchiveLimits):
        raise ExcelArchiveSafetyError(
            "Invalid Excel archive resource limits."
        )

    try:
        with captured.open_binary() as stream:
            with ZipFile(stream, mode="r") as archive:
                members = archive.infolist()

                if not members:
                    raise ExcelArchiveSafetyError(
                        "Excel archive is empty."
                    )

                if len(members) > limits.max_members:
                    raise ExcelArchiveSafetyError(
                        "Excel archive exceeds the member limit."
                    )

                seen_names: set[str] = set()
                file_names: set[str] = set()

                declared_total = 0

                # Validate every archive member before
                # beginning decompression.

                for member in members:
                    name = member.orig_filename

                    _validate_member_name(name)

                    if name != member.filename:
                        raise ExcelArchiveSafetyError(
                            "Excel archive contains an invalid member name."
                        )

                    identity = name.rstrip("/").casefold()

                    if identity in seen_names:
                        raise ExcelArchiveSafetyError(
                            "Excel archive contains duplicate members."
                        )

                    seen_names.add(identity)

                    if member.flag_bits & 0x1:
                        raise ExcelArchiveSafetyError(
                            "Encrypted Excel archive members are unsupported."
                        )

                    if member.compress_type not in {
                        ZIP_STORED,
                        ZIP_DEFLATED,
                    }:
                        raise ExcelArchiveSafetyError(
                            "Unsupported Excel archive compression."
                        )

                    mode = member.external_attr >> 16

                    file_type = stat.S_IFMT(mode)

                    if file_type not in {
                        0,
                        stat.S_IFREG,
                        stat.S_IFDIR,
                    }:
                        raise ExcelArchiveSafetyError(
                            "Excel archive contains an unsupported member type."
                        )

                    if (
                        member.file_size < 0
                        or member.compress_size < 0
                    ):
                        raise ExcelArchiveSafetyError(
                            "Excel archive contains invalid member sizes."
                        )

                    if member.file_size > limits.max_member_bytes:
                        raise ExcelArchiveSafetyError(
                            "Excel archive exceeds the individual member limit."
                        )

                    if member.is_dir():
                        if member.file_size != 0:
                            raise ExcelArchiveSafetyError(
                                "Excel archive contains an invalid directory."
                            )
                    else:
                        file_names.add(name)

                    declared_total += member.file_size

                    if (
                        declared_total
                        > limits.max_uncompressed_bytes
                    ):
                        raise ExcelArchiveSafetyError(
                            "Excel archive exceeds the total uncompressed limit."
                        )

                if not REQUIRED_WORKBOOK_MEMBERS.issubset(
                    file_names
                ):
                    raise ExcelArchiveSafetyError(
                        "Required Excel workbook components are missing."
                    )

                # Decompress all members in bounded chunks.
                # Reading through EOF also exercises ZIP CRC
                # validation performed by Python's zipfile.

                actual_total = 0

                for member in members:
                    actual_member = 0

                    with archive.open(member, mode="r") as reader:
                        while True:
                            remaining_member = (
                                limits.max_member_bytes
                                - actual_member
                            )

                            remaining_total = (
                                limits.max_uncompressed_bytes
                                - actual_total
                            )

                            chunk = reader.read(
                                min(
                                    ARCHIVE_READ_CHUNK_BYTES,
                                    remaining_member + 1,
                                    remaining_total + 1,
                                )
                            )

                            if not chunk:
                                break

                            actual_member += len(chunk)
                            actual_total += len(chunk)

                            if (
                                actual_member
                                > limits.max_member_bytes
                            ):
                                raise ExcelArchiveSafetyError(
                                    "Excel archive exceeds the individual member limit."
                                )

                            if (
                                actual_total
                                > limits.max_uncompressed_bytes
                            ):
                                raise ExcelArchiveSafetyError(
                                    "Excel archive exceeds the total uncompressed limit."
                                )

                    if actual_member != member.file_size:
                        raise ExcelArchiveSafetyError(
                            "Excel archive member size mismatch."
                        )

                if actual_total != declared_total:
                    raise ExcelArchiveSafetyError(
                        "Excel archive size verification failed."
                    )

                return ExcelArchiveEvidence(
                    member_count=len(members),
                    uncompressed_bytes=actual_total,
                )

    except ExcelArchiveSafetyError:
        raise

    except (
        BadZipFile,
        zlib.error,
        OSError,
        ValueError,
        RuntimeError,
        EOFError,
        NotImplementedError,
    ):
        raise ExcelArchiveSafetyError(
            "Excel archive could not be safely verified."
        ) from None
