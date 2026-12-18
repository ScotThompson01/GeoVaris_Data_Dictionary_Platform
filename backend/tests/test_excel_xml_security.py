"""XML security tests using synthetic captured Excel workbooks."""

import io

from dataclasses import FrozenInstanceError
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from openpyxl import Workbook

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services.verified_file_reading import (
    acquire_verified_file,
)
from app.services.excel_archive_safety import (
    ExcelArchiveLimits,
)
from app.services.excel_xml_security import (
    DEFAULT_MAX_XML_DEPTH,
    DEFAULT_MAX_XML_ELEMENTS,
    DEFAULT_MAX_XML_ATTRIBUTES,
    ExcelXMLLimits,
    ExcelXMLSecurityError,
    ExcelXMLSecurityEvidence,
    verify_excel_xml,
)


REL_NS = (
    "http://schemas.openxmlformats.org/"
    "package/2006/relationships"
)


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

        hidden = workbook.create_sheet("Hidden")
        hidden.sheet_state = "hidden"
        hidden.append(["id"])
        hidden.append([2])

        workbook.save(stream)

        return stream.getvalue()

    finally:
        workbook.close()


def _relationship_document(
    target="worksheets/sheet1.xml",
    mode="Internal",
    relationship_type="worksheet",
):
    return (
        f'<Relationships xmlns="{REL_NS}">'
        f'<Relationship Id="rId1" '
        f'Type="http://schemas.openxmlformats.org/'
        f'officeDocument/2006/relationships/'
        f'{relationship_type}" '
        f'Target="{target}" '
        f'TargetMode="{mode}"/>'
        f'</Relationships>'
    ).encode("utf-8")


def _minimal_members():
    relationships = (
        f'<Relationships xmlns="{REL_NS}"/>'
    ).encode("utf-8")

    return {
        "[Content_Types].xml": b"<Types/>",
        "_rels/.rels": relationships,
        "xl/workbook.xml": b"<workbook/>",
        "xl/_rels/workbook.xml.rels": relationships,
    }


def _archive_bytes(overrides=None):
    members = _minimal_members()

    if overrides:
        members.update(overrides)

    stream = io.BytesIO()

    with ZipFile(
        stream,
        mode="w",
        compression=ZIP_DEFLATED,
    ) as archive:
        for name, content in members.items():
            archive.writestr(name, content)

    return stream.getvalue()


def test_default_xml_limits():
    limits = ExcelXMLLimits()

    assert limits.max_depth == (
        DEFAULT_MAX_XML_DEPTH
    ) == 64

    assert limits.max_elements == (
        DEFAULT_MAX_XML_ELEMENTS
    ) == 8_000_000

    assert limits.max_attributes == (
        DEFAULT_MAX_XML_ATTRIBUTES
    ) == 64


def test_valid_excel_workbook(capture):
    evidence = verify_excel_xml(
        capture(_workbook_bytes())
    )

    assert isinstance(
        evidence,
        ExcelXMLSecurityEvidence,
    )

    assert evidence.xml_member_count > 0
    assert evidence.element_count > 0
    assert evidence.maximum_depth > 0
    assert evidence.relationship_count > 0


def test_minimal_xml_structure(capture):
    evidence = verify_excel_xml(
        capture(_archive_bytes())
    )

    assert evidence.xml_member_count == 4
    assert evidence.element_count == 4
    assert evidence.maximum_depth == 1
    assert evidence.relationship_count == 0


@pytest.mark.parametrize(
    "encoding",
    ["utf-8", "utf-16", "utf-8-sig"],
)
def test_supported_xml_encodings(capture, encoding):
    content = (
        "<workbook><name>Example</name></workbook>"
    ).encode(encoding)

    evidence = verify_excel_xml(
        capture(
            _archive_bytes({
                "xl/workbook.xml": content,
            })
        )
    )

    assert evidence.maximum_depth == 2


def test_predefined_xml_entities_accepted(capture):
    content = (
        b"<workbook>"
        b"&amp;&lt;&gt;&quot;&apos;&#65;"
        b"</workbook>"
    )

    evidence = verify_excel_xml(
        capture(
            _archive_bytes({
                "xl/workbook.xml": content,
            })
        )
    )

    assert evidence.element_count == 4


@pytest.mark.parametrize(
    "content",
    [
        b"<!DOCTYPE workbook><workbook/>",
        (
            b'<!DOCTYPE workbook ['
            b'<!ENTITY sample "synthetic">'
            b']><workbook>&sample;</workbook>'
        ),
        (
            b'<!DOCTYPE workbook SYSTEM '
            b'"file:///synthetic.xml">'
            b'<workbook/>'
        ),
        (
            b'<!DOCTYPE workbook ['
            b'<!ENTITY sample SYSTEM '
            b'"file:///synthetic.xml">'
            b']><workbook>&sample;</workbook>'
        ),
    ],
)
def test_dtd_and_entity_declarations_rejected(
    capture,
    content,
):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="document type declarations",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/workbook.xml": content,
                })
            )
        )


def test_utf16_dtd_rejected(capture):
    content = (
        "<!DOCTYPE workbook><workbook/>"
    ).encode("utf-16")

    with pytest.raises(
        ExcelXMLSecurityError,
        match="document type declarations",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/workbook.xml": content,
                })
            )
        )


@pytest.mark.parametrize(
    "member",
    [
        "xl/worksheets/sheet1.xml",
        "xl/sharedStrings.xml",
        "xl/styles.xml",
        "xl/drawings/synthetic.vml",
        "xl/custom/SYNTHETIC.XML",
    ],
)
def test_dtd_rejected_in_additional_xml_members(
    capture,
    member,
):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="document type declarations",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    member: b"<!DOCTYPE x><x/>",
                })
            )
        )


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"<workbook>",
        b"<workbook></wrong>",
        b"<workbook/><extra/>",
        b"<workbook>&undefined;</workbook>",
        b"<workbook>\x00</workbook>",
        b"<workbook>\xff</workbook>",
    ],
)
def test_malformed_xml_rejected(capture, content):
    with pytest.raises(ExcelXMLSecurityError):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/workbook.xml": content,
                })
            )
        )


@pytest.mark.parametrize(
    "target",
    [
        "worksheets/sheet1.xml",
        "/xl/worksheets/sheet1.xml",
        "../worksheets/sheet1.xml",
    ],
)
def test_internal_relationship_syntax_accepted(
    capture,
    target,
):
    evidence = verify_excel_xml(
        capture(
            _archive_bytes({
                "xl/_rels/workbook.xml.rels":
                    _relationship_document(target),
            })
        )
    )

    assert evidence.relationship_count == 1


def test_external_relationship_mode_rejected(capture):
    content = _relationship_document(
        target="https://example.invalid/workbook.xlsx",
        mode="External",
    )

    with pytest.raises(
        ExcelXMLSecurityError,
        match="External Excel relationships",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/_rels/workbook.xml.rels":
                        content,
                })
            )
        )


@pytest.mark.parametrize(
    "target",
    [
        "https://example.invalid/workbook.xlsx",
        "file:///synthetic.xlsx",
        "//example.invalid/workbook.xlsx",
        "C:/synthetic.xlsx",
        "xl\\synthetic.xlsx",
    ],
)
def test_external_target_with_internal_mode_rejected(
    capture,
    target,
):
    content = _relationship_document(
        target=target,
        mode="Internal",
    )

    with pytest.raises(
        ExcelXMLSecurityError,
        match="External Excel relationships",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/_rels/workbook.xml.rels":
                        content,
                })
            )
        )


@pytest.mark.parametrize(
    "mode",
    ["external", "Unknown", ""],
)
def test_unsupported_relationship_mode_rejected(
    capture,
    mode,
):
    content = _relationship_document(
        mode=mode,
    )

    with pytest.raises(
        ExcelXMLSecurityError,
        match="External Excel relationships",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/_rels/workbook.xml.rels":
                        content,
                })
            )
        )


@pytest.mark.parametrize(
    "relationship_type",
    ["externalLink", "externalLinkPath"],
)
def test_external_relationship_types_rejected(
    capture,
    relationship_type,
):
    content = _relationship_document(
        relationship_type=relationship_type,
    )

    with pytest.raises(
        ExcelXMLSecurityError,
        match="External Excel relationships",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/_rels/workbook.xml.rels":
                        content,
                })
            )
        )


def test_missing_relationship_target_rejected(capture):
    content = _relationship_document(
        target="",
    )

    with pytest.raises(
        ExcelXMLSecurityError,
        match="Invalid Excel relationship target",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/_rels/workbook.xml.rels":
                        content,
                })
            )
        )


def test_invalid_relationship_root_rejected(capture):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="Invalid Excel relationship document",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "_rels/.rels": b"<invalid/>",
                })
            )
        )


def test_invalid_relationship_child_rejected(capture):
    content = (
        f'<Relationships xmlns="{REL_NS}">'
        f'<invalid/>'
        f'</Relationships>'
    ).encode("utf-8")

    with pytest.raises(
        ExcelXMLSecurityError,
        match="Invalid Excel relationship structure",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "_rels/.rels": content,
                })
            )
        )


def test_exact_depth_limit_accepted(capture):
    evidence = verify_excel_xml(
        capture(
            _archive_bytes({
                "xl/workbook.xml":
                    b"<a><b><c/></b></a>",
            })
        ),
        limits=ExcelXMLLimits(max_depth=3),
    )

    assert evidence.maximum_depth == 3


def test_depth_limit_exceeded(capture):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="nesting limit",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/workbook.xml":
                        b"<a><b><c/></b></a>",
                })
            ),
            limits=ExcelXMLLimits(max_depth=2),
        )


def test_exact_element_limit_accepted(capture):
    evidence = verify_excel_xml(
        capture(_archive_bytes()),
        limits=ExcelXMLLimits(max_elements=4),
    )

    assert evidence.element_count == 4


def test_aggregate_element_limit_exceeded(capture):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="element limit",
    ):
        verify_excel_xml(
            capture(_archive_bytes()),
            limits=ExcelXMLLimits(max_elements=3),
        )


def test_exact_attribute_limit_accepted(capture):
    evidence = verify_excel_xml(
        capture(
            _archive_bytes({
                "xl/workbook.xml":
                    b'<a x="1" y="2"/>',
            })
        ),
        limits=ExcelXMLLimits(max_attributes=2),
    )

    assert evidence.element_count == 4


def test_attribute_limit_exceeded(capture):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="attribute limit",
    ):
        verify_excel_xml(
            capture(
                _archive_bytes({
                    "xl/workbook.xml":
                        b'<a x="1" y="2"/>',
                })
            ),
            limits=ExcelXMLLimits(max_attributes=1),
        )


def test_multiple_xml_read_chunks(capture):
    content = (
        b"<workbook>"
        + b"A" * 150000
        + b"</workbook>"
    )

    evidence = verify_excel_xml(
        capture(
            _archive_bytes({
                "xl/workbook.xml": content,
            })
        )
    )

    assert evidence.element_count == 4


@pytest.mark.parametrize(
    "attribute",
    [
        "max_depth",
        "max_elements",
        "max_attributes",
    ],
)
@pytest.mark.parametrize(
    "value",
    [0, -1, True, False, 1.5, "100", None],
)
def test_invalid_xml_limits(attribute, value):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="Invalid Excel XML resource limit",
    ):
        ExcelXMLLimits(
            **{attribute: value}
        )


def test_invalid_limits_object_rejected(capture):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="Invalid Excel XML resource limits",
    ):
        verify_excel_xml(
            capture(_archive_bytes()),
            limits=None,
        )


def test_archive_verification_required(capture):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="archive safety verification failed",
    ):
        verify_excel_xml(
            capture(b"invalid archive")
        )


def test_archive_limits_enforced(capture):
    with pytest.raises(
        ExcelXMLSecurityError,
        match="archive safety verification failed",
    ):
        verify_excel_xml(
            capture(_archive_bytes()),
            archive_limits=ExcelArchiveLimits(
                max_members=1
            ),
        )


def test_unverified_content_rejected():
    with pytest.raises(
        ExcelXMLSecurityError,
        match="Verified file content is required",
    ):
        verify_excel_xml(b"unverified")


def test_non_excel_content_rejected(capture):
    captured = capture(
        b"id,name\n1,Synthetic\n",
        source_type="csv",
    )

    with pytest.raises(
        ExcelXMLSecurityError,
        match="Excel content is required",
    ):
        verify_excel_xml(captured)


def test_repeat_verification_is_consistent(capture):
    captured = capture(_workbook_bytes())

    assert verify_excel_xml(
        captured
    ) == verify_excel_xml(
        captured
    )


def test_source_change_does_not_change_evidence(capture):
    captured = capture(_workbook_bytes())

    expected = verify_excel_xml(captured)

    captured.evidence.resolved_path.write_bytes(
        b"replacement"
    )

    assert verify_excel_xml(captured) == expected


def test_source_removal_does_not_prevent_verification(
    capture,
):
    captured = capture(_workbook_bytes())

    expected = verify_excel_xml(captured)

    captured.evidence.resolved_path.unlink()

    assert verify_excel_xml(captured) == expected


def test_evidence_is_immutable(capture):
    evidence = verify_excel_xml(
        capture(_archive_bytes())
    )

    with pytest.raises(FrozenInstanceError):
        evidence.element_count = 999


def test_evidence_contains_only_aggregates(capture):
    evidence = verify_excel_xml(
        capture(
            _archive_bytes({
                "xl/SENSITIVE_TEST_NAME.xml":
                    b"<x>SENSITIVE_TEST_VALUE</x>",
            })
        )
    )

    assert set(vars(evidence)) == {
        "xml_member_count",
        "element_count",
        "maximum_depth",
        "relationship_count",
    }

    assert "SENSITIVE_TEST_NAME" not in repr(
        evidence
    )

    assert "SENSITIVE_TEST_VALUE" not in repr(
        evidence
    )


def test_xml_errors_are_sanitized(capture):
    captured = capture(
        _archive_bytes({
            "xl/SENSITIVE_TEST_NAME.xml":
                b"<SENSITIVE_TEST_VALUE>",
        })
    )

    with pytest.raises(
        ExcelXMLSecurityError
    ) as exc:
        verify_excel_xml(captured)

    message = str(exc.value)

    assert "SENSITIVE_TEST_NAME" not in message
    assert "SENSITIVE_TEST_VALUE" not in message

    assert str(
        captured.evidence.resolved_path
    ) not in message


def test_verification_does_not_modify_source(capture):
    content = _workbook_bytes()
    captured = capture(content)

    source = captured.evidence.resolved_path
    before = source.stat()

    verify_excel_xml(captured)

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns


def test_verification_does_not_extract_files(capture):
    captured = capture(_workbook_bytes())

    root = captured.evidence.resolved_path.parent

    before = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    verify_excel_xml(captured)

    after = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    assert before == after
