"""Structural completeness verification for captured source files.

Internal foundation only.

Structural completeness is distinct from Data Quality completeness.
Missing field values are permitted, but incomplete field positions
and ambiguous column definitions are rejected.

No source writes, database operations, raw-data persistence,
or historical snapshot activation are performed.
"""

import csv
from dataclasses import dataclass, field

from app.services.verified_file_reading import (
    VerifiedFileContent,
)


DEFAULT_MAX_COLUMNS = 1024
DEFAULT_MAX_ROWS = 250_000
DEFAULT_MAX_CELLS = 2_000_000


class MetadataCompletenessError(ValueError):
    """Source structure could not be completely verified."""


@dataclass(frozen=True)
class MetadataLimits:
    """Server-controlled structural resource limits."""

    max_columns: int = DEFAULT_MAX_COLUMNS
    max_rows: int = DEFAULT_MAX_ROWS
    max_cells: int = DEFAULT_MAX_CELLS

    def __post_init__(self) -> None:
        for value in (
            self.max_columns,
            self.max_rows,
            self.max_cells,
        ):
            if type(value) is not int or value < 1:
                raise MetadataCompletenessError(
                    "Invalid metadata resource limit."
                )


@dataclass(frozen=True)
class CompleteObjectMetadata:
    """Verified object structure without raw field values."""

    object_type: str
    object_name: str = field(repr=False)
    native_name: str = field(repr=False)
    field_names: tuple[str, ...] = field(repr=False)
    row_count: int

    @property
    def column_count(self) -> int:
        return len(self.field_names)

    @property
    def cell_count(self) -> int:
        return self.row_count * self.column_count


@dataclass(frozen=True)
class FileMetadataCompleteness:
    """Structural metadata produced from captured file content."""

    source_type: str
    objects: tuple[CompleteObjectMetadata, ...] = field(
        repr=False
    )

    @property
    def object_count(self) -> int:
        return len(self.objects)

    @property
    def field_count(self) -> int:
        return sum(
            item.column_count
            for item in self.objects
        )

    @property
    def row_count(self) -> int:
        return sum(
            item.row_count
            for item in self.objects
        )

    @property
    def cell_count(self) -> int:
        return sum(
            item.cell_count
            for item in self.objects
        )


def _normalize_headers(
    values: tuple[str, ...],
    limits: MetadataLimits,
) -> tuple[str, ...]:
    """Normalize headers while preserving their ordinal positions."""

    if not values:
        raise MetadataCompletenessError(
            "Source does not contain a header."
        )

    if len(values) > limits.max_columns:
        raise MetadataCompletenessError(
            "Source exceeds the column limit."
        )

    names = tuple(
        value.strip()
        for value in values
    )

    if any(not name for name in names):
        raise MetadataCompletenessError(
            "Source contains blank column names."
        )

    if any(
        any(
            ord(character) < 32
            or ord(character) == 127
            for character in name
        )
        for name in names
    ):
        raise MetadataCompletenessError(
            "Source contains invalid column names."
        )

    if len(names) != len(set(names)):
        raise MetadataCompletenessError(
            "Source contains duplicate column names."
        )

    return names


def _require_row_limits(
    row_count: int,
    column_count: int,
    limits: MetadataLimits,
) -> None:
    if row_count > limits.max_rows:
        raise MetadataCompletenessError(
            "Source exceeds the row limit."
        )

    if row_count * column_count > limits.max_cells:
        raise MetadataCompletenessError(
            "Source exceeds the cell limit."
        )


def verify_csv_metadata(
    captured: VerifiedFileContent,
    *,
    limits: MetadataLimits = MetadataLimits(),
) -> FileMetadataCompleteness:
    """Verify the complete CSV structure using captured bytes.

    Headers and rows are processed by ordinal position rather
    than dictionary lookup.

    Empty field values are permitted. Ragged records and blank
    physical records are rejected.

    The result contains structural metadata only.
    """

    if captured.source_type != "csv":
        raise MetadataCompletenessError(
            "CSV content is required."
        )

    if not isinstance(limits, MetadataLimits):
        raise MetadataCompletenessError(
            "Invalid metadata resource limits."
        )

    try:
        with captured.open_csv_text() as stream:
            reader = csv.reader(
                stream,
                strict=True,
            )

            try:
                raw_headers = next(reader)
            except StopIteration:
                raise MetadataCompletenessError(
                    "Source does not contain a header."
                ) from None

            field_names = _normalize_headers(
                tuple(raw_headers),
                limits,
            )

            column_count = len(field_names)
            row_count = 0

            for row in reader:
                if len(row) != column_count:
                    raise MetadataCompletenessError(
                        "Source contains an inconsistent row width."
                    )

                if any(
                    "\x00" in value
                    for value in row
                ):
                    raise MetadataCompletenessError(
                        "Source contains invalid CSV content."
                    )

                row_count += 1

                _require_row_limits(
                    row_count,
                    column_count,
                    limits,
                )

        return FileMetadataCompleteness(
            source_type="csv",
            objects=(
                CompleteObjectMetadata(
                    object_type="file",
                    object_name=captured.file_name,
                    native_name=captured.file_name,
                    field_names=field_names,
                    row_count=row_count,
                ),
            ),
        )

    except MetadataCompletenessError:
        raise

    except (
        csv.Error,
        UnicodeError,
        OSError,
        ValueError,
    ):
        raise MetadataCompletenessError(
            "CSV structure could not be verified."
        ) from None
