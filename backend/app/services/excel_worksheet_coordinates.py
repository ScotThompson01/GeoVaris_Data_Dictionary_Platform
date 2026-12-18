"""Bounded inspection of captured Excel worksheet coordinates.

Declared worksheet dimensions are not trusted.

Actual row and cell coordinates are inspected before
worksheet expansion by a higher-level workbook reader.

This service is an internal structural foundation.
It does not establish complete workbook metadata or
authorize historical snapshot creation.
"""

import re

from dataclasses import dataclass, field
from xml.parsers import expat
from zipfile import ZipFile

from app.services.verified_file_reading import (
    VerifiedFileContent,
)
from app.services.excel_xml_security import (
    ExcelXMLSecurityError,
    verify_excel_xml,
)
from app.services.file_metadata_completeness import (
    MetadataLimits,
)


DEFAULT_MAX_WORKSHEETS = 64
READ_CHUNK_BYTES = 64 * 1024

SHEET_NS = (
    "http://schemas.openxmlformats.org/"
    "spreadsheetml/2006/main"
)

WORKSHEET = SHEET_NS + "}worksheet"
SHEET_DATA = SHEET_NS + "}sheetData"
ROW = SHEET_NS + "}row"
CELL = SHEET_NS + "}c"
FORMULA = SHEET_NS + "}f"

CELL_REFERENCE = re.compile(
    r"([A-Z]{1,3})([1-9][0-9]{0,6})",
    re.ASCII,
)

ROW_REFERENCE = re.compile(
    r"[1-9][0-9]{0,6}",
    re.ASCII,
)


class ExcelWorksheetCoordinateError(ValueError):
    """Worksheet coordinates could not be verified."""


@dataclass(frozen=True)
class WorksheetCoordinateEvidence:
    """Structural evidence without raw cell values."""

    member_name: str = field(repr=False)

    header_width: int

    maximum_row: int

    maximum_column: int

    explicit_cell_count: int

    @property
    def data_row_count(self) -> int:
        return self.maximum_row - 1

    @property
    def data_cell_count(self) -> int:
        return (
            self.data_row_count
            * self.header_width
        )


@dataclass(frozen=True)
class WorkbookCoordinateEvidence:
    """Aggregate worksheet coordinate evidence."""

    worksheets: tuple[
        WorksheetCoordinateEvidence, ...
    ] = field(repr=False)

    @property
    def worksheet_count(self) -> int:
        return len(self.worksheets)

    @property
    def data_cell_count(self) -> int:
        return sum(
            sheet.data_cell_count
            for sheet in self.worksheets
        )


def _reject_xml_declaration(*args):
    raise ExcelWorksheetCoordinateError(
        "Unsupported worksheet XML declaration."
    )


def _parse_row_number(value: str) -> int:
    if not ROW_REFERENCE.fullmatch(value):
        raise ExcelWorksheetCoordinateError(
            "Invalid worksheet row coordinate."
        )

    result = int(value)

    if result > 1_048_576:
        raise ExcelWorksheetCoordinateError(
            "Worksheet row coordinate exceeds Excel limits."
        )

    return result


def _parse_cell_reference(
    reference: str,
) -> tuple[int, int]:

    match = CELL_REFERENCE.fullmatch(reference)

    if match is None:
        raise ExcelWorksheetCoordinateError(
            "Invalid worksheet cell coordinate."
        )

    letters, row_text = match.groups()

    column = 0

    for letter in letters:
        column = (
            column * 26
            + ord(letter)
            - ord("A")
            + 1
        )

    if column > 16_384:
        raise ExcelWorksheetCoordinateError(
            "Worksheet column coordinate exceeds Excel limits."
        )

    return (
        _parse_row_number(row_text),
        column,
    )


def _inspect_worksheet(
    archive: ZipFile,
    member_name: str,
    limits: MetadataLimits,
) -> WorksheetCoordinateEvidence:

    stack: list[str] = []

    sheet_data_seen = False

    current_row = 0
    previous_row = 0

    previous_column = 0

    maximum_column = 0
    header_width = 0
    explicit_cell_count = 0

    parser = expat.ParserCreate(
        namespace_separator="}"
    )

    parser.SetParamEntityParsing(
        expat.XML_PARAM_ENTITY_PARSING_NEVER
    )

    parser.StartDoctypeDeclHandler = (
        _reject_xml_declaration
    )

    parser.EntityDeclHandler = (
        _reject_xml_declaration
    )

    parser.ExternalEntityRefHandler = (
        _reject_xml_declaration
    )

    def start_element(name, attributes):
        nonlocal sheet_data_seen
        nonlocal current_row
        nonlocal previous_row
        nonlocal previous_column
        nonlocal maximum_column
        nonlocal header_width
        nonlocal explicit_cell_count

        parent = (
            stack[-1]
            if stack
            else None
        )

        if not stack and name != WORKSHEET:
            raise ExcelWorksheetCoordinateError(
                "Invalid worksheet document."
            )

        if name == SHEET_DATA:
            if (
                parent != WORKSHEET
                or sheet_data_seen
            ):
                raise ExcelWorksheetCoordinateError(
                    "Invalid worksheet data structure."
                )

            sheet_data_seen = True

        elif name == ROW:
            if parent != SHEET_DATA:
                raise ExcelWorksheetCoordinateError(
                    "Invalid worksheet row structure."
                )

            row_number = _parse_row_number(
                attributes.get("r", "")
            )

            if row_number <= previous_row:
                raise ExcelWorksheetCoordinateError(
                    "Worksheet rows are duplicated or unordered."
                )

            if (
                row_number - 1
                > limits.max_rows
            ):
                raise ExcelWorksheetCoordinateError(
                    "Worksheet exceeds the row limit."
                )

            current_row = row_number
            previous_row = row_number
            previous_column = 0

            if (
                current_row > 1
                and header_width == 0
            ):
                raise ExcelWorksheetCoordinateError(
                    "Worksheet does not contain a header."
                )

            if (
                max(current_row - 1, 0)
                * header_width
                > limits.max_cells
            ):
                raise ExcelWorksheetCoordinateError(
                    "Worksheet exceeds the cell limit."
                )

        elif name == CELL:
            if parent != ROW:
                raise ExcelWorksheetCoordinateError(
                    "Invalid worksheet cell structure."
                )

            row_number, column = (
                _parse_cell_reference(
                    attributes.get("r", "")
                )
            )

            if row_number != current_row:
                raise ExcelWorksheetCoordinateError(
                    "Worksheet cell and row coordinates disagree."
                )

            if column <= previous_column:
                raise ExcelWorksheetCoordinateError(
                    "Worksheet cells are duplicated or unordered."
                )

            if column > limits.max_columns:
                raise ExcelWorksheetCoordinateError(
                    "Worksheet exceeds the column limit."
                )

            previous_column = column

            maximum_column = max(
                maximum_column,
                column,
            )

            explicit_cell_count += 1

            if current_row == 1:
                if column != header_width + 1:
                    raise ExcelWorksheetCoordinateError(
                        "Worksheet header contains missing cells."
                    )

                header_width = column

            elif column > header_width:
                raise ExcelWorksheetCoordinateError(
                    "Worksheet contains cells beyond the header."
                )

        elif name == FORMULA:
            if parent != CELL:
                raise ExcelWorksheetCoordinateError(
                    "Invalid worksheet formula structure."
                )

            if current_row == 1:
                raise ExcelWorksheetCoordinateError(
                    "Formula-based worksheet headers are unsupported."
                )

        elif parent in {SHEET_DATA, ROW}:
            raise ExcelWorksheetCoordinateError(
                "Unsupported worksheet data structure."
            )

        stack.append(name)

    def end_element(name):
        nonlocal current_row

        if name == ROW:
            current_row = 0

        stack.pop()

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element

    with archive.open(
        member_name,
        mode="r",
    ) as reader:
        while True:
            chunk = reader.read(
                READ_CHUNK_BYTES
            )

            if not chunk:
                break

            parser.Parse(chunk, False)

        parser.Parse(b"", True)

    if (
        not sheet_data_seen
        or header_width == 0
        or previous_row == 0
    ):
        raise ExcelWorksheetCoordinateError(
            "Worksheet does not contain a header."
        )

    return WorksheetCoordinateEvidence(
        member_name=member_name,
        header_width=header_width,
        maximum_row=previous_row,
        maximum_column=maximum_column,
        explicit_cell_count=explicit_cell_count,
    )


def verify_excel_worksheet_coordinates(
    captured: VerifiedFileContent,
    *,
    limits: MetadataLimits = MetadataLimits(),
    max_worksheets: int = DEFAULT_MAX_WORKSHEETS,
) -> WorkbookCoordinateEvidence:
    """Inspect conventional worksheet XML members.

    Workbook relationship reconciliation is a separate
    prerequisite for complete metadata verification.
    """

    if not isinstance(captured, VerifiedFileContent):
        raise ExcelWorksheetCoordinateError(
            "Verified file content is required."
        )

    if captured.source_type != "excel":
        raise ExcelWorksheetCoordinateError(
            "Excel content is required."
        )

    if not isinstance(limits, MetadataLimits):
        raise ExcelWorksheetCoordinateError(
            "Invalid worksheet resource limits."
        )

    if (
        type(max_worksheets) is not int
        or max_worksheets < 1
    ):
        raise ExcelWorksheetCoordinateError(
            "Invalid worksheet count limit."
        )

    try:
        verify_excel_xml(captured)

        worksheets = []
        total_cells = 0

        with captured.open_binary() as stream:
            with ZipFile(stream, mode="r") as archive:

                members = sorted(
                    member.filename
                    for member in archive.infolist()
                    if (
                        not member.is_dir()
                        and member.filename.startswith(
                            "xl/worksheets/"
                        )
                        and member.filename.endswith(
                            ".xml"
                        )
                        and "/" not in (
                            member.filename[
                                len("xl/worksheets/"):
                            ]
                        )
                    )
                )

                if not members:
                    raise ExcelWorksheetCoordinateError(
                        "Worksheet components are missing."
                    )

                if len(members) > max_worksheets:
                    raise ExcelWorksheetCoordinateError(
                        "Workbook exceeds the worksheet limit."
                    )

                for member_name in members:
                    evidence = _inspect_worksheet(
                        archive,
                        member_name,
                        limits,
                    )

                    total_cells += (
                        evidence.data_cell_count
                    )

                    if total_cells > limits.max_cells:
                        raise ExcelWorksheetCoordinateError(
                            "Workbook exceeds the total cell limit."
                        )

                    worksheets.append(evidence)

        return WorkbookCoordinateEvidence(
            worksheets=tuple(worksheets)
        )

    except ExcelWorksheetCoordinateError:
        raise

    except ExcelXMLSecurityError:
        raise ExcelWorksheetCoordinateError(
            "Excel XML security verification failed."
        ) from None

    except Exception:
        raise ExcelWorksheetCoordinateError(
            "Worksheet coordinates could not be safely verified."
        ) from None
