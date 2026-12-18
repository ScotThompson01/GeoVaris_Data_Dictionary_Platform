"""Extract verified Excel worksheet header metadata.

Reads captured XLSX content without evaluating formulas,
extracting archive files, or retaining worksheet data rows.

Supports inline text and conventional shared-string headers.

This is an internal metadata foundation, not an
authorization boundary or snapshot activation service.
"""

import re

from dataclasses import dataclass, field
from xml.parsers import expat
from zipfile import ZipFile

from app.services.verified_file_reading import (
    VerifiedFileContent,
)
from app.services.file_metadata_completeness import (
    CompleteObjectMetadata,
    FileMetadataCompleteness,
    MetadataLimits,
)
from app.services.excel_workbook_relationships import (
    ExcelWorkbookRelationshipError,
    reconcile_excel_workbook,
    _read_relationships,
    _read_control_xml,
)
from app.services.excel_worksheet_coordinates import (
    DEFAULT_MAX_WORKSHEETS,
)


SHEET_NS = (
    "http://schemas.openxmlformats.org/"
    "spreadsheetml/2006/main"
)

DOCUMENT_REL_NS = (
    "http://schemas.openxmlformats.org/"
    "officeDocument/2006/relationships"
)

CONTENT_TYPE_NS = (
    "http://schemas.openxmlformats.org/"
    "package/2006/content-types"
)

SHARED_STRING_REL_TYPE = (
    DOCUMENT_REL_NS + "/sharedStrings"
)

SHARED_STRING_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument."
    "spreadsheetml.sharedStrings+xml"
)

SHARED_STRING_MEMBER = "xl/sharedStrings.xml"

MAX_HEADER_LENGTH = 255
MAX_TOTAL_HEADER_CHARACTERS = 2_000_000
MAX_TOTAL_HEADER_FIELDS = 16_384
MAX_SHARED_STRINGS = 500_000
MAX_SHARED_STRING_BYTES = 16 * 1024 * 1024
MAX_HEADER_VALUE_LENGTH = 32_767
READ_CHUNK_BYTES = 64 * 1024

SHARED_INDEX = re.compile(
    r"0|[1-9][0-9]{0,8}",
    re.ASCII,
)


class ExcelHeaderVerificationError(ValueError):
    """Excel header metadata could not be verified."""


@dataclass(frozen=True)
class _HeaderCell:
    cell_type: str

    value: str = field(repr=False)


def _tag(name: str) -> str:
    return SHEET_NS + "}" + name


def _reject_declaration(*args):
    raise ExcelHeaderVerificationError(
        "Unsupported XML declaration."
    )


def _create_parser():
    parser = expat.ParserCreate(
        namespace_separator="}"
    )

    parser.SetParamEntityParsing(
        expat.XML_PARAM_ENTITY_PARSING_NEVER
    )

    parser.StartDoctypeDeclHandler = (
        _reject_declaration
    )

    parser.EntityDeclHandler = (
        _reject_declaration
    )

    parser.ExternalEntityRefHandler = (
        _reject_declaration
    )

    return parser


def _parse_member(
    archive: ZipFile,
    member_name: str,
    parser,
) -> None:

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


class _HeaderBudget:
    """Bound aggregate retained header text and field counts."""

    def __init__(self):
        self.characters = 0
        self.fields = 0

    def add_characters(self, count: int) -> None:
        self.characters += count

        if self.characters > MAX_TOTAL_HEADER_CHARACTERS:
            raise ExcelHeaderVerificationError(
                "Workbook exceeds the aggregate header text limit."
            )

    def add_fields(self, count: int) -> None:
        self.fields += count

        if self.fields > MAX_TOTAL_HEADER_FIELDS:
            raise ExcelHeaderVerificationError(
                "Workbook exceeds the aggregate header field limit."
            )

class _TextStructure:
    """Validate supported plain and rich-text XML structures."""

    def __init__(self, root_name: str):
        self.root_name = root_name
        self.mode = None
        self.run_count = 0
        self.run_text_seen = False
        self.run_properties_seen = False

    def start(self, path: tuple[str, ...]) -> None:
        """Validate an element relative to the text container."""

        if path == (_tag("t"),):
            if self.mode is not None:
                self.reject()

            self.mode = "plain"
            return

        if path == (_tag("r"),):
            if self.mode == "plain":
                self.reject()

            self.mode = "rich"
            self.run_count += 1
            self.run_text_seen = False
            self.run_properties_seen = False
            return

        if path == (_tag("r"), _tag("t")):
            if self.run_text_seen:
                self.reject()

            self.run_text_seen = True
            return

        if path == (_tag("r"), _tag("rPr")):
            if (
                self.run_properties_seen
                or self.run_text_seen
            ):
                self.reject()

            self.run_properties_seen = True
            return

        if (
            len(path) == 3
            and path[:2] == (
                _tag("r"),
                _tag("rPr"),
            )
            and path[2] in {
                _tag("rFont"),
                _tag("charset"),
                _tag("family"),
                _tag("b"),
                _tag("i"),
                _tag("strike"),
                _tag("outline"),
                _tag("shadow"),
                _tag("condense"),
                _tag("extend"),
                _tag("color"),
                _tag("sz"),
                _tag("u"),
                _tag("vertAlign"),
                _tag("scheme"),
            }
        ):
            return

        self.reject()

    def end(self, path: tuple[str, ...]) -> None:
        if (
            path == (_tag("r"),)
            and not self.run_text_seen
        ):
            self.reject()

    def finish(self) -> None:
        if self.mode not in {"plain", "rich"}:
            self.reject()

        if self.mode == "rich" and not self.run_count:
            self.reject()

    @staticmethod
    def reject() -> None:
        raise ExcelHeaderVerificationError(
            "Unsupported or ambiguous header text structure."
        )

def _read_header_cells(
    archive: ZipFile,
    member_name: str,
    expected_width: int,
    budget: _HeaderBudget,
) -> tuple[_HeaderCell, ...]:

    parser = _create_parser()

    stack: list[str] = []

    header_row = False
    cell_type = None
    chunks: list[str] = []
    value_length = 0

    inline_seen = False
    scalar_seen = False

    cells: list[_HeaderCell] = []
    text_structure = None
    cell_depth = None

    def start_element(name, attributes):
        nonlocal header_row
        nonlocal cell_type
        nonlocal chunks
        nonlocal value_length
        nonlocal inline_seen
        nonlocal scalar_seen
        nonlocal text_structure
        nonlocal cell_depth

        parent = (
            stack[-1]
            if stack
            else None
        )

        if name == _tag("row"):
            header_row = (
                attributes.get("r") == "1"
            )

        if header_row:

            if (
                name == _tag("c")
                and parent == _tag("row")
            ):
                cell_type = attributes.get(
                    "t",
                    "n",
                )

                if cell_type not in {
                    "inlineStr",
                    "s",
                    "str",
                }:
                    raise ExcelHeaderVerificationError(
                        "Unsupported worksheet header value type."
                    )

                chunks = []
                value_length = 0
                inline_seen = False
                scalar_seen = False
                text_structure = None
                cell_depth = len(stack)

            elif cell_type is not None:

                if name == _tag("f"):
                    raise ExcelHeaderVerificationError(
                        "Formula headers are unsupported."
                    )

                if name == _tag("is"):
                    if (
                        cell_type != "inlineStr"
                        or parent != _tag("c")
                        or inline_seen
                    ):
                        raise ExcelHeaderVerificationError(
                            "Invalid inline header structure."
                        )

                    inline_seen = True
                    text_structure = _TextStructure("is")

                elif name == _tag("v"):
                    if (
                        cell_type == "inlineStr"
                        or parent != _tag("c")
                        or scalar_seen
                    ):
                        raise ExcelHeaderVerificationError(
                            "Invalid scalar header structure."
                        )

                    scalar_seen = True

                else:
                    path = tuple(
                        stack[cell_depth + 1:]
                    ) + (name,)

                    if (
                        cell_type != "inlineStr"
                        or text_structure is None
                        or path[:1] != (_tag("is"),)
                    ):
                        raise ExcelHeaderVerificationError(
                            "Invalid header text structure."
                        )

                    text_structure.start(path[1:])

        stack.append(name)

    def character_data(value):
        nonlocal value_length

        if (
            not header_row
            or cell_type is None
            or not stack
        ):
            return

        relative = tuple(stack[-3:])

        inline_text = (
            cell_type == "inlineStr"
            and (
                relative[-2:] == (
                    _tag("is"),
                    _tag("t"),
                )
                or relative == (
                    _tag("is"),
                    _tag("r"),
                    _tag("t"),
                )
            )
        )

        scalar_text = (
            cell_type in {"s", "str"}
            and relative[-2:] == (
                _tag("c"),
                _tag("v"),
            )
        )

        if inline_text or scalar_text:
            budget.add_characters(len(value))
            value_length += len(value)

            if value_length > MAX_HEADER_VALUE_LENGTH:
                raise ExcelHeaderVerificationError(
                    "Worksheet header value exceeds the size limit."
                )

            chunks.append(value)

    def end_element(name):
        nonlocal header_row
        nonlocal cell_type

        if (
            header_row
            and cell_type == "inlineStr"
            and text_structure is not None
            and cell_depth is not None
        ):
            path = tuple(
                stack[cell_depth + 1:]
            )

            if path == (_tag("is"),):
                text_structure.finish()

            elif path[:1] == (_tag("is"),):
                text_structure.end(path[1:])

        if (
            header_row
            and name == _tag("c")
            and cell_type is not None
        ):
            if (
                cell_type == "inlineStr"
                and not inline_seen
            ) or (
                cell_type != "inlineStr"
                and not scalar_seen
            ):
                raise ExcelHeaderVerificationError(
                    "Worksheet header value is missing."
                )

            cells.append(
                _HeaderCell(
                    cell_type=cell_type,
                    value="".join(chunks),
                )
            )

            cell_type = None

        if name == _tag("row"):
            header_row = False

        stack.pop()

    parser.StartElementHandler = start_element
    parser.CharacterDataHandler = character_data
    parser.EndElementHandler = end_element

    _parse_member(
        archive,
        member_name,
        parser,
    )

    if len(cells) != expected_width:
        raise ExcelHeaderVerificationError(
            "Worksheet headers do not match verified coordinates."
        )

    return tuple(cells)


def _shared_string_index(value: str) -> int:
    if not SHARED_INDEX.fullmatch(value):
        raise ExcelHeaderVerificationError(
            "Invalid shared-string header index."
        )

    index = int(value)

    if index >= MAX_SHARED_STRINGS:
        raise ExcelHeaderVerificationError(
            "Shared-string header index exceeds the limit."
        )

    return index


def _verify_shared_string_part(
    archive: ZipFile,
    *,
    required: bool,
) -> bool:

    relationships = _read_relationships(
        archive,
        "xl/_rels/workbook.xml.rels",
    )

    targets = [
        target
        for relationship_type, target
        in relationships.values()
        if relationship_type == SHARED_STRING_REL_TYPE
    ]

    root = _read_control_xml(
        archive,
        "[Content_Types].xml",
    )

    overrides = [
        child.get("PartName", "")
        for child in root
        if (
            child.tag
            == f"{{{CONTENT_TYPE_NS}}}Override"
            and child.get("ContentType")
            == SHARED_STRING_CONTENT_TYPE
        )
    ]

    exists = (
        SHARED_STRING_MEMBER
        in archive.namelist()
    )

    if not targets and not overrides and not exists:
        if required:
            raise ExcelHeaderVerificationError(
                "Required shared-string component is missing."
            )

        return False

    if (
        len(targets) != 1
        or targets[0] not in {
            "sharedStrings.xml",
            "/xl/sharedStrings.xml",
        }
        or overrides != [
            "/xl/sharedStrings.xml"
        ]
        or not exists
    ):
        raise ExcelHeaderVerificationError(
            "Shared-string components do not reconcile."
        )

    if (
        archive.getinfo(
            SHARED_STRING_MEMBER
        ).file_size
        > MAX_SHARED_STRING_BYTES
    ):
        raise ExcelHeaderVerificationError(
            "Shared-string component exceeds the size limit."
        )

    return True


def _read_required_shared_strings(
    archive: ZipFile,
    required_indices: set[int],
    budget: _HeaderBudget,
) -> dict[int, str]:

    parser = _create_parser()

    stack: list[str] = []

    index = -1
    active = False
    chunks: list[str] = []
    value_length = 0

    results: dict[int, str] = {}
    text_structure = None

    def start_element(name, attributes):
        nonlocal index
        nonlocal active
        nonlocal chunks
        nonlocal value_length
        nonlocal text_structure

        parent = (
            stack[-1]
            if stack
            else None
        )

        if not stack and name != _tag("sst"):
            raise ExcelHeaderVerificationError(
                "Invalid shared-string document."
            )

        if name == _tag("si"):
            if parent != _tag("sst"):
                raise ExcelHeaderVerificationError(
                    "Invalid shared-string structure."
                )

            index += 1

            if index >= MAX_SHARED_STRINGS:
                raise ExcelHeaderVerificationError(
                    "Shared-string count exceeds the limit."
                )

            active = index in required_indices

            chunks = []
            value_length = 0
            text_structure = _TextStructure("si")

        elif active:
            if text_structure is None:
                raise ExcelHeaderVerificationError(
                    "Invalid shared-string header structure."
                )

            path = tuple(stack[2:]) + (name,)
            text_structure.start(path)

        stack.append(name)

    def character_data(value):
        nonlocal value_length

        if not active:
            return

        relative = tuple(stack[-3:])

        if (
            relative[-2:] == (
                _tag("si"),
                _tag("t"),
            )
            or relative == (
                _tag("si"),
                _tag("r"),
                _tag("t"),
            )
        ):
            budget.add_characters(len(value))
            value_length += len(value)

            if value_length > MAX_HEADER_VALUE_LENGTH:
                raise ExcelHeaderVerificationError(
                    "Shared-string header exceeds the size limit."
                )

            chunks.append(value)

    def end_element(name):
        nonlocal active

        if active and text_structure is not None:
            if name == _tag("si"):
                text_structure.finish()
            else:
                text_structure.end(tuple(stack[2:]))

        if name == _tag("si"):
            if active:
                results[index] = "".join(chunks)

            active = False

        stack.pop()

    parser.StartElementHandler = start_element
    parser.CharacterDataHandler = character_data
    parser.EndElementHandler = end_element

    _parse_member(
        archive,
        SHARED_STRING_MEMBER,
        parser,
    )

    if set(results) != required_indices:
        raise ExcelHeaderVerificationError(
            "Referenced shared-string header is missing."
        )

    return results


def _normalize_header(value: str) -> str:

    if any(
        ord(character) < 32
        or ord(character) == 127
        for character in value
    ):
        raise ExcelHeaderVerificationError(
            "Worksheet header contains invalid characters."
        )

    normalized = value.strip()

    if not normalized:
        raise ExcelHeaderVerificationError(
            "Worksheet contains a blank header."
        )

    if len(normalized) > MAX_HEADER_LENGTH:
        raise ExcelHeaderVerificationError(
            "Worksheet header exceeds the length limit."
        )

    return normalized


def verify_excel_metadata(
    captured: VerifiedFileContent,
    *,
    limits: MetadataLimits = MetadataLimits(),
    max_worksheets: int = DEFAULT_MAX_WORKSHEETS,
) -> FileMetadataCompleteness:
    """Return normalized structural metadata from captured XLSX."""

    if not isinstance(captured, VerifiedFileContent):
        raise ExcelHeaderVerificationError(
            "Verified file content is required."
        )

    if captured.source_type != "excel":
        raise ExcelHeaderVerificationError(
            "Excel content is required."
        )

    try:
        reconciled = reconcile_excel_workbook(
            captured,
            limits=limits,
            max_worksheets=max_worksheets,
        )

        with captured.open_binary() as stream:
            with ZipFile(stream, mode="r") as archive:

                worksheet_headers = []
                required_indices = set()
                budget = _HeaderBudget()

                for worksheet in reconciled.worksheets:

                    budget.add_fields(
                        worksheet.coordinates.header_width
                    )

                    cells = _read_header_cells(
                        archive,
                        worksheet.coordinates.member_name,
                        worksheet.coordinates.header_width,
                        budget,
                    )

                    for cell in cells:
                        if cell.cell_type == "s":
                            required_indices.add(
                                _shared_string_index(
                                    cell.value
                                )
                            )

                    worksheet_headers.append(
                        (worksheet, cells)
                    )

                has_shared_strings = (
                    _verify_shared_string_part(
                        archive,
                        required=bool(required_indices),
                    )
                )

                shared_strings = {}

                if has_shared_strings:
                    shared_strings = (
                        _read_required_shared_strings(
                            archive,
                            required_indices,
                            budget,
                        )
                    )

                objects = []
                output_budget = _HeaderBudget()

                for worksheet, cells in worksheet_headers:

                    names = []

                    for cell in cells:
                        value = cell.value

                        if cell.cell_type == "s":
                            value = shared_strings[
                                _shared_string_index(value)
                            ]

                        normalized = _normalize_header(value)

                        output_budget.add_characters(
                            len(normalized)
                        )

                        names.append(normalized)

                    if len(set(names)) != len(names):
                        raise ExcelHeaderVerificationError(
                            "Worksheet contains duplicate headers."
                        )

                    objects.append(
                        CompleteObjectMetadata(
                            object_type="worksheet",
                            object_name=worksheet.worksheet_name,
                            native_name=(
                                f"{captured.file_name}:"
                                f"{worksheet.worksheet_name}"
                            ),
                            field_names=tuple(names),
                            row_count=(
                                worksheet.coordinates
                                .data_row_count
                            ),
                        )
                    )

                return FileMetadataCompleteness(
                    source_type="excel",
                    objects=tuple(objects),
                )

    except ExcelHeaderVerificationError:
        raise

    except ExcelWorkbookRelationshipError:
        raise ExcelHeaderVerificationError(
            "Workbook relationship verification failed."
        ) from None

    except Exception:
        raise ExcelHeaderVerificationError(
            "Excel header metadata could not be safely verified."
        ) from None
