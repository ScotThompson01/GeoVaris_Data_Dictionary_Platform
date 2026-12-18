"""Workbook relationship reconciliation security tests."""

import io

from dataclasses import FrozenInstanceError
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from openpyxl import Workbook

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services.verified_file_reading import (
    acquire_verified_file,
)
from app.services.file_metadata_completeness import (
    MetadataLimits,
)
from app.services.excel_workbook_relationships import (
    ExcelWorkbookRelationshipError,
    WorkbookRelationshipEvidence,
    MAX_CONTROL_XML_BYTES,
    reconcile_excel_workbook,
)


SHEET_NS = (
    "http://schemas.openxmlformats.org/"
    "spreadsheetml/2006/main"
)

DOC_REL_NS = (
    "http://schemas.openxmlformats.org/"
    "officeDocument/2006/relationships"
)

PKG_REL_NS = (
    "http://schemas.openxmlformats.org/"
    "package/2006/relationships"
)

CT_NS = (
    "http://schemas.openxmlformats.org/"
    "package/2006/content-types"
)

WORKBOOK = "xl/workbook.xml"
WORKBOOK_RELS = "xl/_rels/workbook.xml.rels"
PACKAGE_RELS = "_rels/.rels"
CONTENT_TYPES = "[Content_Types].xml"

SHEET1 = "xl/worksheets/sheet1.xml"
SHEET2 = "xl/worksheets/sheet2.xml"
SHEET3 = "xl/worksheets/sheet3.xml"

WORKSHEET_TYPE = DOC_REL_NS + "/worksheet"

WORKSHEET_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument."
    "spreadsheetml.worksheet+xml"
)

WORKBOOK_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument."
    "spreadsheetml.sheet.main+xml"
)


def _tag(namespace, name):
    return f"{{{namespace}}}{name}"


@pytest.fixture
def capture(tmp_path):
    base = tmp_path.resolve() / "projects"
    base.mkdir()

    project_id = uuid4()
    root = base / str(project_id)
    root.mkdir()

    def create(content, source_type="excel"):
        suffix = (
            ".xlsx"
            if source_type == "excel"
            else ".csv"
        )

        source = root / ("synthetic" + suffix)
        source.write_bytes(content)

        binding = FileScopeBinding(
            project_id=project_id,
            data_source_id=uuid4(),
            source_type=source_type,
            registered_file_name=source.name,
        )

        return acquire_verified_file(
            base,
            binding,
            source.name,
        )

    return create


def _workbook_bytes():
    stream = io.BytesIO()
    workbook = Workbook()

    try:
        sheet = workbook.active
        sheet.title = "Customers"
        sheet.append(["id", "name"])
        sheet.append([1, "Synthetic"])

        hidden = workbook.create_sheet("Reference")
        hidden.sheet_state = "hidden"
        hidden.append(["code"])
        hidden.append(["A"])

        very_hidden = workbook.create_sheet("Internal")
        very_hidden.sheet_state = "veryHidden"
        very_hidden.append(["key"])

        workbook.save(stream)

        return stream.getvalue()

    finally:
        workbook.close()


def _members():
    with ZipFile(
        io.BytesIO(_workbook_bytes()),
        mode="r",
    ) as archive:
        return {
            name: archive.read(name)
            for name in archive.namelist()
        }


def _pack(members):
    stream = io.BytesIO()

    with ZipFile(
        stream,
        mode="w",
        compression=ZIP_DEFLATED,
    ) as archive:
        for name, content in members.items():
            archive.writestr(name, content)

    return stream.getvalue()


def _edit(members, part, change):
    root = ET.fromstring(members[part])

    change(root)

    members[part] = ET.tostring(
        root,
        encoding="utf-8",
    )


def _sheets(root):
    return root.find(
        _tag(SHEET_NS, "sheets")
    )


def _worksheet_relationships(root):
    return [
        child
        for child in root
        if child.get("Type") == WORKSHEET_TYPE
    ]


def _override(root, part):
    return next(
        child
        for child in root
        if child.get("PartName") == "/" + part
    )


def _set_sheet_attribute(
    members,
    index,
    attribute,
    value,
):
    def change(root):
        _sheets(root)[index].set(
            attribute,
            value,
        )

    _edit(members, WORKBOOK, change)


def _set_relationship_attribute(
    members,
    index,
    attribute,
    value,
):
    def change(root):
        _worksheet_relationships(root)[index].set(
            attribute,
            value,
        )

    _edit(members, WORKBOOK_RELS, change)


def test_valid_workbook_reconciliation(capture):
    evidence = reconcile_excel_workbook(
        capture(_workbook_bytes())
    )

    assert isinstance(
        evidence,
        WorkbookRelationshipEvidence,
    )

    assert evidence.worksheet_count == 3
    assert evidence.hidden_worksheet_count == 2
    assert evidence.data_cell_count == 3


def test_workbook_declaration_order_preserved(capture):
    members = _members()

    def change(root):
        sheets = _sheets(root)
        sheets[:] = list(reversed(list(sheets)))

    _edit(members, WORKBOOK, change)

    evidence = reconcile_excel_workbook(
        capture(_pack(members))
    )

    assert [
        sheet.worksheet_name
        for sheet in evidence.worksheets
    ] == [
        "Internal",
        "Reference",
        "Customers",
    ]

    assert [
        sheet.coordinates.member_name
        for sheet in evidence.worksheets
    ] == [SHEET3, SHEET2, SHEET1]


def test_hidden_worksheet_states_preserved(capture):
    evidence = reconcile_excel_workbook(
        capture(_workbook_bytes())
    )

    assert [
        sheet.visibility
        for sheet in evidence.worksheets
    ] == [
        "visible",
        "hidden",
        "veryHidden",
    ]


def test_sheet_identifiers_preserved(capture):
    evidence = reconcile_excel_workbook(
        capture(_workbook_bytes())
    )

    assert [
        sheet.sheet_id
        for sheet in evidence.worksheets
    ] == [1, 2, 3]


def test_coordinates_bound_to_correct_worksheet(capture):
    evidence = reconcile_excel_workbook(
        capture(_workbook_bytes())
    )

    assert [
        sheet.coordinates.header_width
        for sheet in evidence.worksheets
    ] == [2, 1, 1]

    assert [
        sheet.coordinates.data_row_count
        for sheet in evidence.worksheets
    ] == [1, 1, 0]


@pytest.mark.parametrize(
    "target",
    [
        "/xl/worksheets/sheet1.xml",
        "worksheets/sheet1.xml",
    ],
)
def test_supported_worksheet_targets(capture, target):
    members = _members()

    _set_relationship_attribute(
        members,
        0,
        "Target",
        target,
    )

    evidence = reconcile_excel_workbook(
        capture(_pack(members))
    )

    assert (
        evidence.worksheets[0]
        .coordinates.member_name
        == SHEET1
    )


@pytest.mark.parametrize(
    "target",
    [
        "xl/workbook.xml",
        "/xl/workbook.xml",
    ],
)
def test_supported_package_workbook_targets(
    capture,
    target,
):
    members = _members()

    def change(root):
        for child in root:
            if child.get("Type") == (
                DOC_REL_NS + "/officeDocument"
            ):
                child.set("Target", target)

    _edit(members, PACKAGE_RELS, change)

    assert reconcile_excel_workbook(
        capture(_pack(members))
    ).worksheet_count == 3


@pytest.mark.parametrize(
    "name",
    ["Customers", "CUSTOMERS", "customers"],
)
def test_duplicate_worksheet_names_rejected(
    capture,
    name,
):
    members = _members()

    _set_sheet_attribute(
        members,
        1,
        "name",
        name,
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Duplicate worksheet name",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        " Leading",
        "Trailing ",
        "A" * 32,
        "Invalid/Name",
        "Invalid:Name",
        "Invalid?Name",
        "Invalid[Name",
        "Invalid\\Name",
        "'Leading",
        "Trailing'",
        "Invalid\tName",
    ],
)
def test_invalid_worksheet_names_rejected(
    capture,
    name,
):
    members = _members()

    _set_sheet_attribute(
        members,
        0,
        "name",
        name,
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid worksheet name",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "identifier",
    ["", "0", "-1", "01", "1.5", "ABC"],
)
def test_invalid_sheet_identifiers_rejected(
    capture,
    identifier,
):
    members = _members()

    _set_sheet_attribute(
        members,
        0,
        "sheetId",
        identifier,
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid worksheet identifier",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_duplicate_sheet_identifier_rejected(capture):
    members = _members()

    _set_sheet_attribute(
        members,
        1,
        "sheetId",
        "1",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="duplicate worksheet identifier",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_sheet_identifier_overflow_rejected(capture):
    members = _members()

    _set_sheet_attribute(
        members,
        0,
        "sheetId",
        "4294967296",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="worksheet identifier",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "state",
    ["", "unknown", "Hidden", "VISIBLE"],
)
def test_invalid_visibility_rejected(capture, state):
    members = _members()

    _set_sheet_attribute(
        members,
        0,
        "state",
        state,
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid worksheet visibility state",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_default_visibility_is_visible(capture):
    members = _members()

    def change(root):
        _sheets(root)[0].attrib.pop(
            "state",
            None,
        )

    _edit(members, WORKBOOK, change)

    evidence = reconcile_excel_workbook(
        capture(_pack(members))
    )

    assert evidence.worksheets[0].visibility == (
        "visible"
    )


def test_no_visible_worksheet_rejected(capture):
    members = _members()

    _set_sheet_attribute(
        members,
        0,
        "state",
        "hidden",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="no visible worksheet",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_missing_worksheet_relationship_rejected(
    capture,
):
    members = _members()

    _set_sheet_attribute(
        members,
        0,
        _tag(DOC_REL_NS, "id"),
        "rIdMissing",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Worksheet relationship is missing",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_duplicate_worksheet_relationship_rejected(
    capture,
):
    members = _members()

    _set_sheet_attribute(
        members,
        1,
        _tag(DOC_REL_NS, "id"),
        "rId1",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Duplicate worksheet relationship",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_duplicate_relationship_identifier_rejected(
    capture,
):
    members = _members()

    _set_relationship_attribute(
        members,
        1,
        "Id",
        "rId1",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Duplicate workbook relationship identifier",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "identifier",
    ["", "1bad", "bad id", "x" * 129],
)
def test_invalid_relationship_identifier_rejected(
    capture,
    identifier,
):
    members = _members()

    _set_sheet_attribute(
        members,
        0,
        _tag(DOC_REL_NS, "id"),
        identifier,
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid workbook relationship identifier",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_duplicate_worksheet_target_rejected(capture):
    members = _members()

    _set_relationship_attribute(
        members,
        1,
        "Target",
        "/xl/worksheets/sheet1.xml",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Duplicate worksheet relationship target",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "target",
    [
        "worksheets/../worksheets/sheet1.xml",
        "./worksheets/sheet1.xml",
        "../xl/worksheets/sheet1.xml",
        "worksheets/sub/sheet1.xml",
        "worksheets/sheet1.XML",
        "worksheets/sheet%31.xml",
        "worksheets/sheet1.xml?x=1",
        "worksheets/sheet1.xml#fragment",
        "/custom/sheet1.xml",
    ],
)
def test_unsupported_worksheet_targets_rejected(
    capture,
    target,
):
    members = _members()

    _set_relationship_attribute(
        members,
        0,
        "Target",
        target,
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unsupported worksheet relationship target",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_unverified_worksheet_target_rejected(capture):
    members = _members()

    _set_relationship_attribute(
        members,
        0,
        "Target",
        "worksheets/missing.xml",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Worksheet target was not verified",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "sheet_type",
    ["chartsheet", "dialogsheet", "macrosheet"],
)
def test_unsupported_sheet_type_rejected(
    capture,
    sheet_type,
):
    members = _members()

    _set_relationship_attribute(
        members,
        0,
        "Type",
        DOC_REL_NS + "/" + sheet_type,
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unsupported workbook sheet type",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_unreferenced_worksheet_relationship_rejected(
    capture,
):
    members = _members()

    def change(root):
        ET.SubElement(
            root,
            _tag(PKG_REL_NS, "Relationship"),
            {
                "Id": "rIdUnused",
                "Type": WORKSHEET_TYPE,
                "Target": "worksheets/sheet1.xml",
            },
        )

    _edit(members, WORKBOOK_RELS, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unreferenced worksheet relationship",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_unreferenced_verified_worksheet_rejected(
    capture,
):
    members = _members()

    extra = "xl/worksheets/extra.xml"

    members[extra] = members[SHEET1]

    def change(root):
        ET.SubElement(
            root,
            _tag(CT_NS, "Override"),
            {
                "PartName": "/" + extra,
                "ContentType": WORKSHEET_CONTENT_TYPE,
            },
        )

    _edit(members, CONTENT_TYPES, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unreferenced verified worksheet",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_missing_worksheet_component_rejected(capture):
    members = _members()
    del members[SHEET2]

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Worksheet content types do not reconcile",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_missing_worksheet_content_type_rejected(
    capture,
):
    members = _members()

    def change(root):
        root.remove(_override(root, SHEET1))

    _edit(members, CONTENT_TYPES, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Worksheet content types do not reconcile",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_incorrect_worksheet_content_type_rejected(
    capture,
):
    members = _members()

    def change(root):
        _override(root, SHEET1).set(
            "ContentType",
            "application/xml",
        )

    _edit(members, CONTENT_TYPES, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Worksheet content types do not reconcile",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_incorrect_workbook_content_type_rejected(
    capture,
):
    members = _members()

    def change(root):
        _override(root, WORKBOOK).set(
            "ContentType",
            "application/xml",
        )

    _edit(members, CONTENT_TYPES, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unsupported workbook content type",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "part",
    [SHEET1, SHEET1.upper()],
)
def test_duplicate_content_type_override_rejected(
    capture,
    part,
):
    members = _members()

    def change(root):
        ET.SubElement(
            root,
            _tag(CT_NS, "Override"),
            {
                "PartName": "/" + part,
                "ContentType": WORKSHEET_CONTENT_TYPE,
            },
        )

    _edit(members, CONTENT_TYPES, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="duplicate content type override",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "content_type",
    [
        WORKSHEET_CONTENT_TYPE,
        WORKBOOK_CONTENT_TYPE,
    ],
)
def test_unsupported_default_content_type_rejected(
    capture,
    content_type,
):
    members = _members()

    def change(root):
        ET.SubElement(
            root,
            _tag(CT_NS, "Default"),
            {
                "Extension": "synthetic",
                "ContentType": content_type,
            },
        )

    _edit(members, CONTENT_TYPES, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unsupported default workbook content type",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_duplicate_default_content_type_rejected(
    capture,
):
    members = _members()

    def change(root):
        ET.SubElement(
            root,
            _tag(CT_NS, "Default"),
            {
                "Extension": "XML",
                "ContentType": "application/xml",
            },
        )

    _edit(members, CONTENT_TYPES, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="duplicate default content type",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_invalid_content_types_root_rejected(capture):
    members = _members()
    members[CONTENT_TYPES] = b"<invalid/>"

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid workbook content types document",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_missing_package_workbook_relationship(
    capture,
):
    members = _members()

    def change(root):
        for child in list(root):
            if child.get("Type") == (
                DOC_REL_NS + "/officeDocument"
            ):
                root.remove(child)

    _edit(members, PACKAGE_RELS, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unsupported workbook package relationship",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_duplicate_package_workbook_relationship(
    capture,
):
    members = _members()

    def change(root):
        ET.SubElement(
            root,
            _tag(PKG_REL_NS, "Relationship"),
            {
                "Id": "rIdExtra",
                "Type": DOC_REL_NS + "/officeDocument",
                "Target": "xl/workbook.xml",
            },
        )

    _edit(members, PACKAGE_RELS, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unsupported workbook package relationship",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_invalid_workbook_package_target(capture):
    members = _members()

    def change(root):
        for child in root:
            if child.get("Type") == (
                DOC_REL_NS + "/officeDocument"
            ):
                child.set(
                    "Target",
                    "xl/alternate.xml",
                )

    _edit(members, PACKAGE_RELS, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unsupported workbook package relationship",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_invalid_workbook_root_rejected(capture):
    members = _members()
    members[WORKBOOK] = b"<invalid/>"

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid workbook document",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_missing_sheet_declarations_rejected(capture):
    members = _members()

    def change(root):
        root.remove(_sheets(root))

    _edit(members, WORKBOOK, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid workbook worksheet declarations",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_duplicate_sheet_declaration_groups_rejected(
    capture,
):
    members = _members()

    def change(root):
        ET.SubElement(
            root,
            _tag(SHEET_NS, "sheets"),
        )

    _edit(members, WORKBOOK, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid workbook worksheet declarations",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_empty_sheet_declarations_rejected(capture):
    members = _members()

    def change(root):
        _sheets(root).clear()

    _edit(members, WORKBOOK, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Invalid workbook worksheet count",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_unsupported_sheet_declaration_rejected(
    capture,
):
    members = _members()

    def change(root):
        _sheets(root)[0].tag = _tag(
            SHEET_NS,
            "unsupported",
        )

    _edit(members, WORKBOOK, change)

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Unsupported worksheet declaration",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_control_xml_size_limit_enforced(capture):
    members = _members()

    members[WORKBOOK] = (
        members[WORKBOOK]
        + b" " * MAX_CONTROL_XML_BYTES
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="control XML exceeds the size limit",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_exact_control_xml_size_limit(capture):
    members = _members()

    members[WORKBOOK] += b" " * (
        MAX_CONTROL_XML_BYTES
        - len(members[WORKBOOK])
    )

    evidence = reconcile_excel_workbook(
        capture(_pack(members))
    )

    assert evidence.worksheet_count == 3


def test_coordinate_limits_enforced(capture):
    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="coordinate verification failed",
    ):
        reconcile_excel_workbook(
            capture(_workbook_bytes()),
            limits=MetadataLimits(
                max_columns=1
            ),
        )


def test_worksheet_count_limit_enforced(capture):
    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="coordinate verification failed",
    ):
        reconcile_excel_workbook(
            capture(_workbook_bytes()),
            max_worksheets=2,
        )


def test_exact_worksheet_count_limit(capture):
    evidence = reconcile_excel_workbook(
        capture(_workbook_bytes()),
        max_worksheets=3,
    )

    assert evidence.worksheet_count == 3


def test_xml_security_prerequisite_enforced(capture):
    members = _members()

    members[WORKBOOK] = (
        b"<!DOCTYPE workbook>"
        + members[WORKBOOK]
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="coordinate verification failed",
    ):
        reconcile_excel_workbook(
            capture(_pack(members))
        )


def test_archive_security_prerequisite_enforced(
    capture,
):
    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="coordinate verification failed",
    ):
        reconcile_excel_workbook(
            capture(b"invalid archive")
        )


def test_unverified_content_rejected():
    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Verified file content is required",
    ):
        reconcile_excel_workbook(b"unverified")


def test_non_excel_content_rejected(capture):
    captured = capture(
        b"id,name\n1,Synthetic\n",
        source_type="csv",
    )

    with pytest.raises(
        ExcelWorkbookRelationshipError,
        match="Excel content is required",
    ):
        reconcile_excel_workbook(captured)


def test_repeat_reconciliation_is_consistent(capture):
    captured = capture(_workbook_bytes())

    assert (
        reconcile_excel_workbook(captured)
        == reconcile_excel_workbook(captured)
    )


def test_source_change_does_not_change_evidence(
    capture,
):
    captured = capture(_workbook_bytes())

    expected = reconcile_excel_workbook(captured)

    captured.evidence.resolved_path.write_bytes(
        b"replacement"
    )

    assert (
        reconcile_excel_workbook(captured)
        == expected
    )


def test_source_removal_does_not_prevent_reconciliation(
    capture,
):
    captured = capture(_workbook_bytes())

    expected = reconcile_excel_workbook(captured)

    captured.evidence.resolved_path.unlink()

    assert (
        reconcile_excel_workbook(captured)
        == expected
    )


def test_evidence_is_immutable(capture):
    evidence = reconcile_excel_workbook(
        capture(_workbook_bytes())
    )

    with pytest.raises(FrozenInstanceError):
        evidence.worksheets = ()

    with pytest.raises(FrozenInstanceError):
        evidence.worksheets[0].sheet_id = 999


def test_evidence_repr_hides_worksheet_names(capture):
    evidence = reconcile_excel_workbook(
        capture(_workbook_bytes())
    )

    assert "Customers" not in repr(evidence)

    assert "Customers" not in repr(
        evidence.worksheets[0]
    )

    assert SHEET1 not in repr(
        evidence.worksheets[0]
    )


def test_errors_are_sanitized(capture):
    members = _members()

    _set_sheet_attribute(
        members,
        0,
        "name",
        "SENSITIVE_TEST_NAME/",
    )

    captured = capture(_pack(members))

    with pytest.raises(
        ExcelWorkbookRelationshipError
    ) as exc:
        reconcile_excel_workbook(captured)

    assert "SENSITIVE_TEST_NAME" not in str(
        exc.value
    )

    assert str(
        captured.evidence.resolved_path
    ) not in str(exc.value)


def test_reconciliation_does_not_modify_source(
    capture,
):
    content = _workbook_bytes()
    captured = capture(content)

    source = captured.evidence.resolved_path
    before = source.stat()

    reconcile_excel_workbook(captured)

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns


def test_reconciliation_does_not_extract_files(
    capture,
):
    captured = capture(_workbook_bytes())

    root = captured.evidence.resolved_path.parent

    before = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    reconcile_excel_workbook(captured)

    after = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    assert before == after
