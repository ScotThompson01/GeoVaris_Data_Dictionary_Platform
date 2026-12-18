"""Excel header extraction and metadata completeness tests."""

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
    FileMetadataCompleteness,
    MetadataLimits,
)
from app.services.excel_header_verification import (
    ExcelHeaderVerificationError,
    MAX_HEADER_LENGTH,
    MAX_SHARED_STRINGS,
    MAX_SHARED_STRING_BYTES,
    verify_excel_metadata,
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

SHEET1 = "xl/worksheets/sheet1.xml"
WORKBOOK_RELS = "xl/_rels/workbook.xml.rels"
CONTENT_TYPES = "[Content_Types].xml"
SHARED_STRINGS = "xl/sharedStrings.xml"

SHARED_REL_TYPE = DOC_REL_NS + "/sharedStrings"

SHARED_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument."
    "spreadsheetml.sharedStrings+xml"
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


def _workbook_bytes(
    headers=("customer_id", "customer_name"),
    *,
    include_hidden=True,
):
    stream = io.BytesIO()
    workbook = Workbook()

    try:
        sheet = workbook.active
        sheet.title = "Customers"

        sheet.append(list(headers))

        sheet.append([
            "SYNTHETIC_PRIVATE_DATA"
            for _ in headers
        ])

        if include_hidden:
            hidden = workbook.create_sheet(
                "Reference"
            )

            hidden.sheet_state = "hidden"
            hidden.append(["status_code"])
            hidden.append(["ACTIVE"])

            internal = workbook.create_sheet(
                "Internal"
            )

            internal.sheet_state = "veryHidden"
            internal.append(["internal_key"])

        workbook.save(stream)

        return stream.getvalue()

    finally:
        workbook.close()


def _members(headers=("customer_id", "customer_name")):
    with ZipFile(
        io.BytesIO(_workbook_bytes(headers)),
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


def _header_cell(root, coordinate="A1"):
    return next(
        cell
        for cell in root.iter(
            _tag(SHEET_NS, "c")
        )
        if cell.get("r") == coordinate
    )


def _set_scalar_header(
    members,
    cell_type,
    value,
    coordinate="A1",
):
    def change(root):
        cell = _header_cell(
            root,
            coordinate,
        )

        for child in list(cell):
            cell.remove(child)

        cell.set("t", cell_type)

        ET.SubElement(
            cell,
            _tag(SHEET_NS, "v"),
        ).text = value

    _edit(members, SHEET1, change)


def _add_shared_strings(
    members,
    values,
    *,
    target="sharedStrings.xml",
):
    root = ET.Element(
        _tag(SHEET_NS, "sst")
    )

    for value in values:
        item = ET.SubElement(
            root,
            _tag(SHEET_NS, "si"),
        )

        ET.SubElement(
            item,
            _tag(SHEET_NS, "t"),
        ).text = value

    members[SHARED_STRINGS] = ET.tostring(
        root,
        encoding="utf-8",
    )

    def add_relationship(root):
        ET.SubElement(
            root,
            _tag(PKG_REL_NS, "Relationship"),
            {
                "Id": "rIdSharedStrings",
                "Type": SHARED_REL_TYPE,
                "Target": target,
            },
        )

    _edit(
        members,
        WORKBOOK_RELS,
        add_relationship,
    )

    def add_content_type(root):
        ET.SubElement(
            root,
            _tag(CT_NS, "Override"),
            {
                "PartName": "/" + SHARED_STRINGS,
                "ContentType": SHARED_CONTENT_TYPE,
            },
        )

    _edit(
        members,
        CONTENT_TYPES,
        add_content_type,
    )


def _remove_shared_relationship(members):
    def change(root):
        for child in list(root):
            if child.get("Type") == SHARED_REL_TYPE:
                root.remove(child)

    _edit(members, WORKBOOK_RELS, change)


def _remove_shared_content_type(members):
    def change(root):
        for child in list(root):
            if child.get("PartName") == (
                "/" + SHARED_STRINGS
            ):
                root.remove(child)

    _edit(members, CONTENT_TYPES, change)


def test_valid_excel_metadata(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert isinstance(
        evidence,
        FileMetadataCompleteness,
    )

    assert evidence.source_type == "excel"
    assert evidence.object_count == 3
    assert evidence.field_count == 4
    assert evidence.row_count == 2
    assert evidence.cell_count == 3


def test_actual_field_names_preserved(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert evidence.objects[0].field_names == (
        "customer_id",
        "customer_name",
    )


def test_object_names_preserved(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert [
        item.object_name
        for item in evidence.objects
    ] == [
        "Customers",
        "Reference",
        "Internal",
    ]


def test_native_names_preserved(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert [
        item.native_name
        for item in evidence.objects
    ] == [
        "synthetic.xlsx:Customers",
        "synthetic.xlsx:Reference",
        "synthetic.xlsx:Internal",
    ]


def test_object_types_are_worksheets(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert all(
        item.object_type == "worksheet"
        for item in evidence.objects
    )


def test_hidden_worksheet_metadata_included(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert evidence.objects[1].field_names == (
        "status_code",
    )

    assert evidence.objects[2].field_names == (
        "internal_key",
    )


def test_header_only_worksheet_has_zero_rows(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert evidence.objects[2].row_count == 0


def test_single_worksheet_workbook(capture):
    evidence = verify_excel_metadata(
        capture(
            _workbook_bytes(
                include_hidden=False
            )
        )
    )

    assert evidence.object_count == 1
    assert evidence.field_count == 2


def test_header_whitespace_normalized(capture):
    evidence = verify_excel_metadata(
        capture(
            _workbook_bytes(
                (" customer_id ", " name ")
            )
        )
    )

    assert evidence.objects[0].field_names == (
        "customer_id",
        "name",
    )


def test_unicode_headers_supported(capture):
    evidence = verify_excel_metadata(
        capture(
            _workbook_bytes(
                ("caf\u00e9", "\u540d\u524d")
            )
        )
    )

    assert evidence.objects[0].field_names == (
        "caf\u00e9",
        "\u540d\u524d",
    )


def test_xml_escaped_header_characters(capture):
    evidence = verify_excel_metadata(
        capture(
            _workbook_bytes(
                ("A & B", "x < y")
            )
        )
    )

    assert evidence.objects[0].field_names == (
        "A & B",
        "x < y",
    )


def test_case_sensitive_header_names(capture):
    evidence = verify_excel_metadata(
        capture(
            _workbook_bytes(("ID", "id"))
        )
    )

    assert evidence.objects[0].field_names == (
        "ID",
        "id",
    )


@pytest.mark.parametrize(
    "headers",
    [
        ("id", "id"),
        ("id", " id "),
        (" id", "id "),
    ],
)
def test_duplicate_normalized_headers_rejected(
    capture,
    headers,
):
    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_workbook_bytes(headers))
        )


@pytest.mark.parametrize(
    "header",
    ["", " ", "   ", "\t", "\n"],
)
def test_blank_headers_rejected(capture, header):
    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(
                _workbook_bytes(
                    (header, "name")
                )
            )
        )


@pytest.mark.parametrize(
    "header",
    [
        "bad\tname",
        "bad\nname",
        "bad\rname",
        "bad\x7fname",
    ],
)
def test_control_characters_rejected(
    capture,
    header,
):
    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(
                _workbook_bytes(
                    (header, "name")
                )
            )
        )


@pytest.mark.parametrize(
    "header",
    [123, 1.5, True, False],
)
def test_non_text_headers_rejected(
    capture,
    header,
):
    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(
                _workbook_bytes(
                    (header, "name")
                )
            )
        )


@pytest.mark.parametrize(
    "header",
    ["=1+1", "=SUM(A2:A3)", "=A2"],
)
def test_formula_headers_rejected(
    capture,
    header,
):
    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(
                _workbook_bytes(
                    (header, "name")
                )
            )
        )


def test_exact_header_length_accepted(capture):
    header = "A" * MAX_HEADER_LENGTH

    evidence = verify_excel_metadata(
        capture(
            _workbook_bytes(
                (header, "name")
            )
        )
    )

    assert (
        evidence.objects[0].field_names[0]
        == header
    )


def test_excessive_header_length_rejected(capture):
    header = "A" * (
        MAX_HEADER_LENGTH + 1
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(
                _workbook_bytes(
                    (header, "name")
                )
            )
        )


def test_scalar_text_header_supported(capture):
    members = _members()

    _set_scalar_header(
        members,
        "str",
        "account_id",
    )

    evidence = verify_excel_metadata(
        capture(_pack(members))
    )

    assert evidence.objects[0].field_names == (
        "account_id",
        "customer_name",
    )


def test_inline_rich_text_header(capture):
    members = _members()

    def change(root):
        cell = _header_cell(root)

        for child in list(cell):
            cell.remove(child)

        inline = ET.SubElement(
            cell,
            _tag(SHEET_NS, "is"),
        )

        for text in ["customer", "_id"]:
            run = ET.SubElement(
                inline,
                _tag(SHEET_NS, "r"),
            )

            ET.SubElement(
                run,
                _tag(SHEET_NS, "t"),
            ).text = text

    _edit(members, SHEET1, change)

    evidence = verify_excel_metadata(
        capture(_pack(members))
    )

    assert (
        evidence.objects[0].field_names[0]
        == "customer_id"
    )


@pytest.mark.parametrize(
    "target",
    [
        "sharedStrings.xml",
        "/xl/sharedStrings.xml",
    ],
)
def test_shared_string_header_supported(
    capture,
    target,
):
    members = _members()

    _add_shared_strings(
        members,
        ["account_id"],
        target=target,
    )

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    evidence = verify_excel_metadata(
        capture(_pack(members))
    )

    assert evidence.objects[0].field_names == (
        "account_id",
        "customer_name",
    )


def test_shared_string_index_order_preserved(
    capture,
):
    members = _members()

    _add_shared_strings(
        members,
        ["name", "id"],
    )

    _set_scalar_header(
        members,
        "s",
        "1",
        "A1",
    )

    _set_scalar_header(
        members,
        "s",
        "0",
        "B1",
    )

    evidence = verify_excel_metadata(
        capture(_pack(members))
    )

    assert evidence.objects[0].field_names == (
        "id",
        "name",
    )


def test_shared_string_rich_text_header(capture):
    members = _members()

    _add_shared_strings(
        members,
        ["placeholder"],
    )

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    def change(root):
        item = root[0]
        item.clear()

        for text in ["account", "_id"]:
            run = ET.SubElement(
                item,
                _tag(SHEET_NS, "r"),
            )

            ET.SubElement(
                run,
                _tag(SHEET_NS, "t"),
            ).text = text

    _edit(
        members,
        SHARED_STRINGS,
        change,
    )

    evidence = verify_excel_metadata(
        capture(_pack(members))
    )

    assert (
        evidence.objects[0].field_names[0]
        == "account_id"
    )


def test_duplicate_shared_and_inline_header(
    capture,
):
    members = _members()

    _add_shared_strings(
        members,
        ["customer_name"],
    )

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "-1",
        "+1",
        "01",
        "1.0",
        "abc",
        " 0",
        "0 ",
        "9999999999",
    ],
)
def test_invalid_shared_string_indices(
    capture,
    value,
):
    members = _members()

    _add_shared_strings(
        members,
        ["id"],
    )

    _set_scalar_header(
        members,
        "s",
        value,
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_shared_string_index_limit(capture):
    members = _members()

    _add_shared_strings(
        members,
        ["id"],
    )

    _set_scalar_header(
        members,
        "s",
        str(MAX_SHARED_STRINGS),
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_missing_shared_string_index(capture):
    members = _members()

    _add_shared_strings(
        members,
        ["id"],
    )

    _set_scalar_header(
        members,
        "s",
        "1",
    )

    with pytest.raises(
        ExcelHeaderVerificationError,
        match="Referenced shared-string header is missing",
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_missing_shared_string_component(capture):
    members = _members()

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    with pytest.raises(
        ExcelHeaderVerificationError,
        match="Required shared-string component is missing",
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "missing",
    [
        "relationship",
        "content_type",
        "archive_member",
    ],
)
def test_incomplete_shared_string_registration(
    capture,
    missing,
):
    members = _members()

    _add_shared_strings(
        members,
        ["id"],
    )

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    if missing == "relationship":
        _remove_shared_relationship(members)

    elif missing == "content_type":
        _remove_shared_content_type(members)

    else:
        del members[SHARED_STRINGS]

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_unsupported_shared_string_target(
    capture,
):
    members = _members()

    _add_shared_strings(
        members,
        ["id"],
        target="alternateStrings.xml",
    )

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_duplicate_shared_string_relationship(
    capture,
):
    members = _members()

    _add_shared_strings(
        members,
        ["id"],
    )

    def change(root):
        ET.SubElement(
            root,
            _tag(PKG_REL_NS, "Relationship"),
            {
                "Id": "rIdSharedExtra",
                "Type": SHARED_REL_TYPE,
                "Target": "sharedStrings.xml",
            },
        )

    _edit(
        members,
        WORKBOOK_RELS,
        change,
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_unused_shared_string_table_supported(
    capture,
):
    members = _members()

    _add_shared_strings(
        members,
        ["UNUSED_PRIVATE_VALUE"],
    )

    evidence = verify_excel_metadata(
        capture(_pack(members))
    )

    assert evidence.objects[0].field_names == (
        "customer_id",
        "customer_name",
    )

    assert (
        "UNUSED_PRIVATE_VALUE"
        not in repr(evidence)
    )


def test_blank_shared_string_header_rejected(
    capture,
):
    members = _members()

    _add_shared_strings(
        members,
        [" "],
    )

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_shared_string_size_limit(capture):
    members = _members()

    _add_shared_strings(
        members,
        ["id"],
    )

    members[SHARED_STRINGS] += (
        b" " * MAX_SHARED_STRING_BYTES
    )

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    with pytest.raises(
        ExcelHeaderVerificationError,
        match="Shared-string component exceeds the size limit",
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_invalid_shared_string_root(capture):
    members = _members()

    _add_shared_strings(
        members,
        ["id"],
    )

    members[SHARED_STRINGS] = (
        b"<invalid/>"
    )

    _set_scalar_header(
        members,
        "s",
        "0",
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_missing_inline_header_value(capture):
    members = _members()

    def change(root):
        cell = _header_cell(root)

        for child in list(cell):
            cell.remove(child)

    _edit(members, SHEET1, change)

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_duplicate_scalar_header_values(capture):
    members = _members()

    _set_scalar_header(
        members,
        "str",
        "id",
    )

    def change(root):
        cell = _header_cell(root)

        ET.SubElement(
            cell,
            _tag(SHEET_NS, "v"),
        ).text = "other"

    _edit(members, SHEET1, change)

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_duplicate_inline_header_values(capture):
    members = _members()

    def change(root):
        cell = _header_cell(root)

        inline = ET.SubElement(
            cell,
            _tag(SHEET_NS, "is"),
        )

        ET.SubElement(
            inline,
            _tag(SHEET_NS, "t"),
        ).text = "other"

    _edit(members, SHEET1, change)

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_data_values_not_retained(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert (
        "SYNTHETIC_PRIVATE_DATA"
        not in repr(evidence)
    )

    assert all(
        "SYNTHETIC_PRIVATE_DATA"
        not in item.field_names
        for item in evidence.objects
    )


def test_coordinate_limits_enforced(capture):
    with pytest.raises(
        ExcelHeaderVerificationError,
        match="Workbook relationship verification failed",
    ):
        verify_excel_metadata(
            capture(_workbook_bytes()),
            limits=MetadataLimits(
                max_columns=1
            ),
        )


def test_worksheet_limit_enforced(capture):
    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_workbook_bytes()),
            max_worksheets=2,
        )


def test_invalid_archive_rejected(capture):
    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(b"invalid archive")
        )


def test_missing_worksheet_rejected(capture):
    members = _members()
    del members[SHEET1]

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_xml_security_prerequisite(capture):
    members = _members()

    members[SHEET1] = (
        b"<!DOCTYPE worksheet>"
        + members[SHEET1]
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


def test_unverified_content_rejected():
    with pytest.raises(
        ExcelHeaderVerificationError,
        match="Verified file content is required",
    ):
        verify_excel_metadata(
            b"unverified"
        )


def test_non_excel_content_rejected(capture):
    captured = capture(
        b"id,name\n1,Synthetic\n",
        source_type="csv",
    )

    with pytest.raises(
        ExcelHeaderVerificationError,
        match="Excel content is required",
    ):
        verify_excel_metadata(captured)


def test_repeat_metadata_is_consistent(capture):
    captured = capture(
        _workbook_bytes()
    )

    assert (
        verify_excel_metadata(captured)
        == verify_excel_metadata(captured)
    )


def test_source_change_does_not_change_metadata(
    capture,
):
    captured = capture(
        _workbook_bytes()
    )

    expected = verify_excel_metadata(
        captured
    )

    captured.evidence.resolved_path.write_bytes(
        b"replacement"
    )

    assert (
        verify_excel_metadata(captured)
        == expected
    )


def test_source_removal_does_not_change_metadata(
    capture,
):
    captured = capture(
        _workbook_bytes()
    )

    expected = verify_excel_metadata(
        captured
    )

    captured.evidence.resolved_path.unlink()

    assert (
        verify_excel_metadata(captured)
        == expected
    )


def test_metadata_is_immutable(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    with pytest.raises(FrozenInstanceError):
        evidence.objects = ()

    with pytest.raises(FrozenInstanceError):
        evidence.objects[0].field_names = ()


def test_metadata_repr_hides_field_names(capture):
    evidence = verify_excel_metadata(
        capture(_workbook_bytes())
    )

    assert "customer_id" not in repr(evidence)

    assert "customer_id" not in repr(
        evidence.objects[0]
    )


def test_errors_are_sanitized(capture):
    secret = "SENSITIVE_HEADER_" + (
        "A" * MAX_HEADER_LENGTH
    )

    captured = capture(
        _workbook_bytes(
            (secret, "name")
        )
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ) as exc:
        verify_excel_metadata(captured)

    assert secret not in str(exc.value)

    assert str(
        captured.evidence.resolved_path
    ) not in str(exc.value)


def test_source_not_modified(capture):
    content = _workbook_bytes()
    captured = capture(content)

    source = captured.evidence.resolved_path
    before = source.stat()

    verify_excel_metadata(captured)

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns


def test_archive_files_not_extracted(capture):
    captured = capture(
        _workbook_bytes()
    )

    root = captured.evidence.resolved_path.parent

    before = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    verify_excel_metadata(captured)

    after = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    assert before == after
