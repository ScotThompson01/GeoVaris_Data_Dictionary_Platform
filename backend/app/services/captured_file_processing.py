"""Process verified file content without reopening source paths.

Internal processing layer. Authorization, trusted registration
loading, transaction ownership and historical activation remain
the responsibility of the discovery orchestration service.
"""

from dataclasses import dataclass, field

from app.connectors.base import DiscoveredField, DiscoveredObject
from app.connectors.csv_connector import CSVConnector
from app.connectors.excel_connector import ExcelConnector
from app.profiling.csv_profiler import CSVProfiler
from app.profiling.excel_profiler import ExcelProfiler
from app.profiling.csv_profiler import FieldProfile as CSVFieldProfile
from app.profiling.excel_profiler import FieldProfile as ExcelFieldProfile
from app.services.verified_file_reading import VerifiedFileContent
from app.services.file_metadata_completeness import (
    CompleteObjectMetadata,
    verify_csv_metadata,
)
from app.services.excel_header_verification import verify_excel_metadata

import csv
from openpyxl import load_workbook


class CapturedFileProcessingError(ValueError):
    """Captured source content could not be processed safely."""


@dataclass(frozen=True)
class ProcessedObject:
    discovered: DiscoveredObject = field(repr=False)
    profiles: tuple[CSVFieldProfile | ExcelFieldProfile, ...] = field(
        repr=False
    )


def _require_matching_structure(
    expected: CompleteObjectMetadata,
    discovered: DiscoveredObject,
    profiles: tuple,
) -> None:
    if (
        discovered.object_type != expected.object_type
        or discovered.object_name != expected.object_name
        or discovered.native_name != expected.native_name
        or discovered.row_count != expected.row_count
        or tuple(f.field_name for f in discovered.fields)
        != expected.field_names
        or tuple(f.ordinal_position for f in discovered.fields)
        != tuple(range(1, expected.column_count + 1))
        or tuple(p.field_name for p in profiles)
        != expected.field_names
        or any(p.row_count != expected.row_count for p in profiles)
        or any(
            not 0 <= p.null_count <= p.row_count
            or not 0 <= p.distinct_count <= p.row_count - p.null_count
            for p in profiles
        )
    ):
        raise CapturedFileProcessingError(
            "Processed metadata does not match verified structure."
        )


def _process_rows(
    expected: CompleteObjectMetadata,
    rows,
    *,
    source_type: str,
) -> ProcessedObject:
    try:
        raw_headers = next(rows)
    except StopIteration:
        raise CapturedFileProcessingError(
            "Verified header is missing."
        ) from None

    headers = tuple(
        str(value).strip() if value is not None else ""
        for value in raw_headers
    )

    if headers != expected.field_names:
        raise CapturedFileProcessingError(
            "Processed headers do not match verified headers."
        )

    is_csv = source_type == "csv"

    connector = CSVConnector() if is_csv else ExcelConnector()
    profiler = CSVProfiler() if is_csv else ExcelProfiler()

    profile_class = (
        CSVFieldProfile if is_csv else ExcelFieldProfile
    )

    values_by_column = [
        [] for _ in expected.field_names
    ]

    row_count = 0

    for row in rows:
        if len(row) != expected.column_count:
            raise CapturedFileProcessingError(
                "Processed row width does not match verified structure."
            )

        row_count += 1

        if row_count > expected.row_count:
            raise CapturedFileProcessingError(
                "Processed row count exceeds verified structure."
            )

        for index, value in enumerate(row):
            if is_csv:
                normalized = value.strip() or None
            else:
                normalized = profiler._normalize_value(value)

            if normalized is not None:
                values_by_column[index].append(normalized)

    if row_count != expected.row_count:
        raise CapturedFileProcessingError(
            "Processed row count does not match verified structure."
        )

    fields = []
    profiles = []

    for ordinal, (name, values) in enumerate(
        zip(expected.field_names, values_by_column),
        start=1,
    ):
        inferred = connector._infer_type(values)

        null_count = row_count - len(values)

        fields.append(
            DiscoveredField(
                field_name=name,
                ordinal_position=ordinal,
                native_data_type=inferred,
                normalized_data_type=inferred,
                is_nullable=null_count > 0,
            )
        )

        strings = (
            values
            if is_csv
            else [profiler._string_value(v) for v in values]
        )

        distinct_count = len(set(strings))
        lengths = [len(v) for v in strings]

        minimum, maximum = profiler._typed_min_max(
            values,
            inferred,
        )

        profiles.append(
            profile_class(
                field_name=name,
                row_count=row_count,
                null_count=null_count,
                null_percentage=profiler._percentage(
                    null_count, row_count
                ),
                distinct_count=distinct_count,
                distinct_percentage=profiler._percentage(
                    distinct_count, row_count
                ),
                minimum_value=minimum,
                maximum_value=maximum,
                minimum_length=min(lengths) if lengths else None,
                maximum_length=max(lengths) if lengths else None,
            )
        )

    discovered = DiscoveredObject(
        object_type=expected.object_type,
        object_name=expected.object_name,
        native_name=expected.native_name,
        row_count=row_count,
        fields=fields,
    )

    result = ProcessedObject(
        discovered=discovered,
        profiles=tuple(profiles),
    )

    _require_matching_structure(
        expected,
        result.discovered,
        result.profiles,
    )

    return result


def process_captured_file(
    captured: VerifiedFileContent,
) -> tuple[ProcessedObject, ...]:
    """Verify and process one immutable captured file.

    No source path is reopened. No database operations or
    persistent raw-data copies are performed.
    """

    if (
        not isinstance(captured, VerifiedFileContent)
        or type(captured.content) is not bytes
        or captured.source_type not in {"csv", "excel"}
    ):
        raise CapturedFileProcessingError(
            "Verified file content is required."
        )

    try:
        if captured.source_type == "csv":
            verified = verify_csv_metadata(captured)

            with captured.open_csv_text() as stream:
                return (
                    _process_rows(
                        verified.objects[0],
                        csv.reader(stream, strict=True),
                        source_type="csv",
                    ),
                )

        verified = verify_excel_metadata(captured)

        with captured.open_binary() as stream:
            workbook = load_workbook(
                stream,
                read_only=True,
                data_only=True,
                keep_links=False,
            )

            try:
                expected_names = tuple(
                    item.object_name
                    for item in verified.objects
                )

                actual_names = tuple(
                    sheet.title
                    for sheet in workbook.worksheets
                )

                if actual_names != expected_names:
                    raise CapturedFileProcessingError(
                        "Workbook worksheet inventory does not match."
                    )

                results = []

                for expected, worksheet in zip(
                    verified.objects,
                    workbook.worksheets,
                ):
                    rows = worksheet.iter_rows(
                        min_row=1,
                        max_row=expected.row_count + 1,
                        min_col=1,
                        max_col=expected.column_count,
                        values_only=True,
                    )

                    results.append(
                        _process_rows(
                            expected,
                            iter(rows),
                            source_type="excel",
                        )
                    )

                return tuple(results)

            finally:
                workbook.close()

    except CapturedFileProcessingError:
        raise

    except Exception:
        raise CapturedFileProcessingError(
            "Captured file could not be safely processed."
        ) from None
