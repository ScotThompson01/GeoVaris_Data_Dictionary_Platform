"""Reconcile workbook declarations with verified worksheets.

Supports conventional transitional XLSX worksheet layouts.

Every declared worksheet must resolve to exactly one
coordinate-verified archive member.

This service does not validate header values or authorize
historical snapshot creation.
"""

import re

from dataclasses import dataclass, field
from xml.etree import ElementTree
from zipfile import ZipFile

from app.services.verified_file_reading import (
    VerifiedFileContent,
)
from app.services.file_metadata_completeness import (
    MetadataLimits,
)
from app.services.excel_worksheet_coordinates import (
    DEFAULT_MAX_WORKSHEETS,
    ExcelWorksheetCoordinateError,
    WorksheetCoordinateEvidence,
    verify_excel_worksheet_coordinates,
)


SHEET_NS = (
    "http://schemas.openxmlformats.org/"
    "spreadsheetml/2006/main"
)

DOCUMENT_REL_NS = (
    "http://schemas.openxmlformats.org/"
    "officeDocument/2006/relationships"
)

PACKAGE_REL_NS = (
    "http://schemas.openxmlformats.org/"
    "package/2006/relationships"
)

CONTENT_TYPE_NS = (
    "http://schemas.openxmlformats.org/"
    "package/2006/content-types"
)

WORKSHEET_REL_TYPE = (
    DOCUMENT_REL_NS + "/worksheet"
)

WORKBOOK_REL_TYPE = (
    DOCUMENT_REL_NS + "/officeDocument"
)

WORKBOOK_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument."
    "spreadsheetml.sheet.main+xml"
)

WORKSHEET_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument."
    "spreadsheetml.worksheet+xml"
)

MAX_CONTROL_XML_BYTES = 1024 * 1024

WORKSHEET_PATH = re.compile(
    r"xl/worksheets/[A-Za-z0-9_.-]+\.xml",
    re.ASCII,
)

SHEET_ID_PATTERN = re.compile(
    r"[1-9][0-9]{0,9}",
    re.ASCII,
)

RELATIONSHIP_ID_PATTERN = re.compile(
    r"[A-Za-z_][A-Za-z0-9_.-]{0,127}",
    re.ASCII,
)


class ExcelWorkbookRelationshipError(ValueError):
    """Workbook relationships could not be verified."""


@dataclass(frozen=True)
class ReconciledWorksheet:
    """A declared worksheet and its verified coordinates."""

    worksheet_name: str = field(repr=False)

    sheet_id: int

    visibility: str

    relationship_id: str = field(repr=False)

    coordinates: WorksheetCoordinateEvidence = field(
        repr=False
    )


@dataclass(frozen=True)
class WorkbookRelationshipEvidence:
    """Reconciled worksheets in workbook declaration order."""

    worksheets: tuple[
        ReconciledWorksheet, ...
    ] = field(repr=False)

    @property
    def worksheet_count(self) -> int:
        return len(self.worksheets)

    @property
    def hidden_worksheet_count(self) -> int:
        return sum(
            sheet.visibility != "visible"
            for sheet in self.worksheets
        )

    @property
    def data_cell_count(self) -> int:
        return sum(
            sheet.coordinates.data_cell_count
            for sheet in self.worksheets
        )


def _tag(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}"


def _read_control_xml(
    archive: ZipFile,
    member_name: str,
) -> ElementTree.Element:
    """Read bounded control XML after XML security preflight."""

    member = archive.getinfo(member_name)

    if member.file_size > MAX_CONTROL_XML_BYTES:
        raise ExcelWorkbookRelationshipError(
            "Workbook control XML exceeds the size limit."
        )

    with archive.open(member, mode="r") as reader:
        content = reader.read(
            MAX_CONTROL_XML_BYTES + 1
        )

    if len(content) > MAX_CONTROL_XML_BYTES:
        raise ExcelWorkbookRelationshipError(
            "Workbook control XML exceeds the size limit."
        )

    return ElementTree.fromstring(content)


def _validate_sheet_name(name: str) -> None:
    if (
        not name
        or len(name) > 31
        or name != name.strip()
        or name.startswith("'")
        or name.endswith("'")
        or any(
            character in '[]:*?/\\'
            or ord(character) < 32
            or ord(character) == 127
            for character in name
        )
    ):
        raise ExcelWorkbookRelationshipError(
            "Invalid worksheet name."
        )


def _validate_relationship_id(value: str) -> None:
    if not RELATIONSHIP_ID_PATTERN.fullmatch(value):
        raise ExcelWorkbookRelationshipError(
            "Invalid workbook relationship identifier."
        )


def _read_relationships(
    archive: ZipFile,
    member_name: str,
) -> dict[str, tuple[str, str]]:

    root = _read_control_xml(
        archive,
        member_name,
    )

    if root.tag != _tag(
        PACKAGE_REL_NS,
        "Relationships",
    ):
        raise ExcelWorkbookRelationshipError(
            "Invalid workbook relationship document."
        )

    relationships = {}

    for child in root:
        if child.tag != _tag(
            PACKAGE_REL_NS,
            "Relationship",
        ):
            raise ExcelWorkbookRelationshipError(
                "Invalid workbook relationship structure."
            )

        identifier = child.get("Id", "")
        relationship_type = child.get("Type", "")
        target = child.get("Target", "")
        mode = child.get("TargetMode", "Internal")

        _validate_relationship_id(identifier)

        if identifier in relationships:
            raise ExcelWorkbookRelationshipError(
                "Duplicate workbook relationship identifier."
            )

        if (
            not relationship_type
            or not target
            or mode != "Internal"
        ):
            raise ExcelWorkbookRelationshipError(
                "Invalid workbook relationship."
            )

        relationships[identifier] = (
            relationship_type,
            target,
        )

    return relationships


def _verify_package_workbook(
    archive: ZipFile,
) -> None:

    relationships = _read_relationships(
        archive,
        "_rels/.rels",
    )

    targets = [
        target
        for relationship_type, target
        in relationships.values()
        if relationship_type == WORKBOOK_REL_TYPE
    ]

    if (
        len(targets) != 1
        or targets[0] not in {
            "xl/workbook.xml",
            "/xl/workbook.xml",
        }
    ):
        raise ExcelWorkbookRelationshipError(
            "Unsupported workbook package relationship."
        )


def _resolve_worksheet_target(
    target: str,
) -> str:

    if target.startswith("/"):
        member_name = target[1:]

    else:
        member_name = "xl/" + target

    if not WORKSHEET_PATH.fullmatch(
        member_name
    ):
        raise ExcelWorkbookRelationshipError(
            "Unsupported worksheet relationship target."
        )

    return member_name


def _verify_content_types(
    archive: ZipFile,
    worksheet_members: set[str],
) -> None:

    root = _read_control_xml(
        archive,
        "[Content_Types].xml",
    )

    if root.tag != _tag(
        CONTENT_TYPE_NS,
        "Types",
    ):
        raise ExcelWorkbookRelationshipError(
            "Invalid workbook content types document."
        )

    overrides = {}
    defaults = {}

    for child in root:
        content_type = child.get(
            "ContentType",
            "",
        )

        if not content_type:
            raise ExcelWorkbookRelationshipError(
                "Invalid workbook content type."
            )

        if child.tag == _tag(
            CONTENT_TYPE_NS,
            "Override",
        ):
            part = child.get("PartName", "")

            if (
                not part.startswith("/")
                or part.startswith("//")
                or part.casefold() in overrides
            ):
                raise ExcelWorkbookRelationshipError(
                    "Invalid or duplicate content type override."
                )

            overrides[part.casefold()] = (
                part,
                content_type,
            )

        elif child.tag == _tag(
            CONTENT_TYPE_NS,
            "Default",
        ):
            extension = child.get(
                "Extension",
                "",
            ).casefold()

            if (
                not extension
                or extension in defaults
            ):
                raise ExcelWorkbookRelationshipError(
                    "Invalid or duplicate default content type."
                )

            defaults[extension] = content_type

        else:
            raise ExcelWorkbookRelationshipError(
                "Unsupported workbook content type structure."
            )

    if overrides.get(
        "/xl/workbook.xml"
    ) != (
        "/xl/workbook.xml",
        WORKBOOK_CONTENT_TYPE,
    ):
        raise ExcelWorkbookRelationshipError(
            "Unsupported workbook content type."
        )

    declared_worksheet_parts = {
        part[1:]
        for part, content_type
        in overrides.values()
        if content_type == WORKSHEET_CONTENT_TYPE
    }

    if (
        declared_worksheet_parts
        != worksheet_members
    ):
        raise ExcelWorkbookRelationshipError(
            "Worksheet content types do not reconcile."
        )

    if (
        WORKSHEET_CONTENT_TYPE
        in defaults.values()
        or WORKBOOK_CONTENT_TYPE
        in defaults.values()
    ):
        raise ExcelWorkbookRelationshipError(
            "Unsupported default workbook content type."
        )


def reconcile_excel_workbook(
    captured: VerifiedFileContent,
    *,
    limits: MetadataLimits = MetadataLimits(),
    max_worksheets: int = DEFAULT_MAX_WORKSHEETS,
) -> WorkbookRelationshipEvidence:
    """Reconcile declared worksheets against verified coordinates."""

    if not isinstance(captured, VerifiedFileContent):
        raise ExcelWorkbookRelationshipError(
            "Verified file content is required."
        )

    if captured.source_type != "excel":
        raise ExcelWorkbookRelationshipError(
            "Excel content is required."
        )

    try:
        coordinate_evidence = (
            verify_excel_worksheet_coordinates(
                captured,
                limits=limits,
                max_worksheets=max_worksheets,
            )
        )

        coordinates = {
            item.member_name: item
            for item in coordinate_evidence.worksheets
        }

        with captured.open_binary() as stream:
            with ZipFile(stream, mode="r") as archive:

                _verify_package_workbook(archive)

                _verify_content_types(
                    archive,
                    set(coordinates),
                )

                relationships = _read_relationships(
                    archive,
                    "xl/_rels/workbook.xml.rels",
                )

                workbook = _read_control_xml(
                    archive,
                    "xl/workbook.xml",
                )

                if workbook.tag != _tag(
                    SHEET_NS,
                    "workbook",
                ):
                    raise ExcelWorkbookRelationshipError(
                        "Invalid workbook document."
                    )

                sheet_groups = workbook.findall(
                    _tag(SHEET_NS, "sheets")
                )

                if len(sheet_groups) != 1:
                    raise ExcelWorkbookRelationshipError(
                        "Invalid workbook worksheet declarations."
                    )

                declarations = list(
                    sheet_groups[0]
                )

                if (
                    not declarations
                    or len(declarations) > max_worksheets
                ):
                    raise ExcelWorkbookRelationshipError(
                        "Invalid workbook worksheet count."
                    )

                names = set()
                sheet_ids = set()
                used_relationships = set()
                used_members = set()

                reconciled = []

                for declaration in declarations:

                    if declaration.tag != _tag(
                        SHEET_NS,
                        "sheet",
                    ):
                        raise ExcelWorkbookRelationshipError(
                            "Unsupported worksheet declaration."
                        )

                    name = declaration.get(
                        "name",
                        "",
                    )

                    _validate_sheet_name(name)

                    normalized_name = name.casefold()

                    if normalized_name in names:
                        raise ExcelWorkbookRelationshipError(
                            "Duplicate worksheet name."
                        )

                    names.add(normalized_name)

                    sheet_id_text = declaration.get(
                        "sheetId",
                        "",
                    )

                    if not SHEET_ID_PATTERN.fullmatch(
                        sheet_id_text
                    ):
                        raise ExcelWorkbookRelationshipError(
                            "Invalid worksheet identifier."
                        )

                    sheet_id = int(sheet_id_text)

                    if (
                        sheet_id > 4_294_967_295
                        or sheet_id in sheet_ids
                    ):
                        raise ExcelWorkbookRelationshipError(
                            "Invalid or duplicate worksheet identifier."
                        )

                    sheet_ids.add(sheet_id)

                    visibility = declaration.get(
                        "state",
                        "visible",
                    )

                    if visibility not in {
                        "visible",
                        "hidden",
                        "veryHidden",
                    }:
                        raise ExcelWorkbookRelationshipError(
                            "Invalid worksheet visibility state."
                        )

                    relationship_id = declaration.get(
                        _tag(DOCUMENT_REL_NS, "id"),
                        "",
                    )

                    _validate_relationship_id(
                        relationship_id
                    )

                    if (
                        relationship_id
                        in used_relationships
                    ):
                        raise ExcelWorkbookRelationshipError(
                            "Duplicate worksheet relationship."
                        )

                    relationship = relationships.get(
                        relationship_id
                    )

                    if relationship is None:
                        raise ExcelWorkbookRelationshipError(
                            "Worksheet relationship is missing."
                        )

                    relationship_type, target = (
                        relationship
                    )

                    if (
                        relationship_type
                        != WORKSHEET_REL_TYPE
                    ):
                        raise ExcelWorkbookRelationshipError(
                            "Unsupported workbook sheet type."
                        )

                    member_name = (
                        _resolve_worksheet_target(
                            target
                        )
                    )

                    if member_name in used_members:
                        raise ExcelWorkbookRelationshipError(
                            "Duplicate worksheet relationship target."
                        )

                    verified = coordinates.get(
                        member_name
                    )

                    if verified is None:
                        raise ExcelWorkbookRelationshipError(
                            "Worksheet target was not verified."
                        )

                    used_relationships.add(
                        relationship_id
                    )

                    used_members.add(
                        member_name
                    )

                    reconciled.append(
                        ReconciledWorksheet(
                            worksheet_name=name,
                            sheet_id=sheet_id,
                            visibility=visibility,
                            relationship_id=relationship_id,
                            coordinates=verified,
                        )
                    )

                worksheet_relationships = {
                    identifier
                    for identifier, relationship
                    in relationships.items()
                    if relationship[0] == WORKSHEET_REL_TYPE
                }

                if (
                    worksheet_relationships
                    != used_relationships
                ):
                    raise ExcelWorkbookRelationshipError(
                        "Unreferenced worksheet relationship."
                    )

                if used_members != set(coordinates):
                    raise ExcelWorkbookRelationshipError(
                        "Unreferenced verified worksheet component."
                    )

                if not any(
                    sheet.visibility == "visible"
                    for sheet in reconciled
                ):
                    raise ExcelWorkbookRelationshipError(
                        "Workbook has no visible worksheet."
                    )

                return WorkbookRelationshipEvidence(
                    worksheets=tuple(reconciled)
                )

    except ExcelWorkbookRelationshipError:
        raise

    except ExcelWorksheetCoordinateError:
        raise ExcelWorkbookRelationshipError(
            "Worksheet coordinate verification failed."
        ) from None

    except Exception:
        raise ExcelWorkbookRelationshipError(
            "Workbook relationships could not be safely verified."
        ) from None
