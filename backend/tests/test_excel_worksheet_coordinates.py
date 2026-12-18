"""Structural worksheet coordinate verification tests."""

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
from app.services.file_metadata_completeness import (
    MetadataLimits,
)
from app.services.excel_worksheet_coordinates import (
    DEFAULT_MAX_WORKSHEETS,
    ExcelWorksheetCoordinateError,
    WorkbookCoordinateEvidence,
    verify_excel_worksheet_coordinates,
)


SHEET_NS = (
    "http://schemas.openxmlformats.org/"
    "spreadsheetml/2006/main"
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


def _cell(reference, value="Synthetic"):
    return (
        f'<c r="{reference}" t="inlineStr">'
        f'<is><t>{value}</t></is>'
        f'</c>'
    )


def _row(number, cells=""):
    return f'<row r="{number}">{cells}</row>'


def _header():
    return _row(
        1,
        _cell("A1", "id")
        + _cell("B1", "name"),
    )


def _worksheet(rows, dimension="A1:B2"):
    return (
        f'<worksheet xmlns="{SHEET_NS}">'
        f'<dimension ref="{dimension}"/>'
        f'<sheetData>{rows}</sheetData>'
        f'</worksheet>'
    ).encode("utf-8")


def _archive_bytes(*worksheets):
    relationships = (
        f'<Relationships xmlns="{REL_NS}"/>'
    ).encode("utf-8")

    members = {
        "[Content_Types].xml": b"<Types/>",
        "_rels/.rels": relationships,
        "xl/workbook.xml": b"<workbook/>",
        "xl/_rels/workbook.xml.rels": relationships,
    }

    for index, worksheet in enumerate(
        worksheets,
        start=1,
    ):
        members[
            f"xl/worksheets/sheet{index}.xml"
        ] = worksheet

    stream = io.BytesIO()

    with ZipFile(
        stream,
        mode="w",
        compression=ZIP_DEFLATED,
    ) as archive:
        for name, content in members.items():
            archive.writestr(name, content)

    return stream.getvalue()


def _real_workbook():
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


def test_default_worksheet_limit():
    assert DEFAULT_MAX_WORKSHEETS == 64


def test_valid_real_workbook(capture):
    evidence = verify_excel_worksheet_coordinates(
        capture(_real_workbook())
    )

    assert isinstance(
        evidence,
        WorkbookCoordinateEvidence,
    )

    assert evidence.worksheet_count == 2
    assert evidence.data_cell_count == 3


def test_valid_worksheet_coordinates(capture):
    content = _worksheet(
        _header()
        + _row(
            2,
            _cell("A2") + _cell("B2"),
        )
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content))
    )

    sheet = evidence.worksheets[0]

    assert sheet.header_width == 2
    assert sheet.maximum_row == 2
    assert sheet.maximum_column == 2
    assert sheet.explicit_cell_count == 4
    assert sheet.data_row_count == 1
    assert sheet.data_cell_count == 2


@pytest.mark.parametrize(
    "dimension",
    [
        "A1",
        "A1:A1",
        "A1:XFD1048576",
        "B2:C3",
        "INVALID",
    ],
)
def test_declared_dimensions_not_trusted(
    capture,
    dimension,
):
    content = _worksheet(
        _header()
        + _row(3, _cell("B3")),
        dimension=dimension,
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content))
    )

    sheet = evidence.worksheets[0]

    assert sheet.header_width == 2
    assert sheet.maximum_row == 3
    assert sheet.data_row_count == 2
    assert sheet.data_cell_count == 4


def test_header_only_worksheet(capture):
    evidence = verify_excel_worksheet_coordinates(
        capture(
            _archive_bytes(
                _worksheet(_header())
            )
        )
    )

    sheet = evidence.worksheets[0]

    assert sheet.header_width == 2
    assert sheet.data_row_count == 0
    assert sheet.data_cell_count == 0


def test_empty_worksheet_rejected(capture):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="does not contain a header",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(
                    _worksheet("")
                )
            )
        )


def test_missing_header_row_rejected(capture):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="does not contain a header",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(
                    _worksheet(
                        _row(2, _cell("A2"))
                    )
                )
            )
        )


def test_empty_header_row_rejected(capture):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="does not contain a header",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(
                    _worksheet(_row(1))
                )
            )
        )


def test_missing_header_coordinate_rejected(capture):
    content = _worksheet(
        _row(
            1,
            _cell("A1") + _cell("C1"),
        )
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="header contains missing cells",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_header_not_starting_at_a1_rejected(capture):
    content = _worksheet(
        _row(1, _cell("B1"))
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="header contains missing cells",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_missing_data_cells_accepted(capture):
    content = _worksheet(
        _header()
        + _row(2, _cell("B2"))
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content))
    )

    assert evidence.data_cell_count == 2

    assert (
        evidence.worksheets[0].explicit_cell_count
        == 3
    )


def test_sparse_rows_counted(capture):
    content = _worksheet(
        _header()
        + _row(100, _cell("A100"))
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content))
    )

    assert evidence.worksheets[0].data_row_count == 99
    assert evidence.data_cell_count == 198


def test_explicit_empty_data_row_counted(capture):
    content = _worksheet(
        _header() + _row(5)
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content))
    )

    assert evidence.data_cell_count == 8


def test_cells_beyond_header_rejected(capture):
    content = _worksheet(
        _header()
        + _row(2, _cell("C2"))
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="cells beyond the header",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


@pytest.mark.parametrize(
    "rows",
    [
        _header() + _row(1, _cell("A1")),
        _header() + _row(3) + _row(2),
        _header() + _row(2) + _row(2),
    ],
)
def test_duplicate_or_unordered_rows_rejected(
    capture,
    rows,
):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="rows are duplicated or unordered",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(
                    _worksheet(rows)
                )
            )
        )


@pytest.mark.parametrize(
    "cells",
    [
        _cell("A1") + _cell("A1"),
        _cell("A1") + _cell("B1") + _cell("A1"),
    ],
)
def test_duplicate_or_unordered_cells_rejected(
    capture,
    cells,
):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="cells are duplicated or unordered",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(
                    _worksheet(_row(1, cells))
                )
            )
        )


@pytest.mark.parametrize(
    "number",
    [
        "",
        "0",
        "-1",
        "01",
        "1.5",
        "ABC",
        "10000000",
    ],
)
def test_invalid_row_coordinates_rejected(
    capture,
    number,
):
    content = _worksheet(
        _row(number, _cell("A1"))
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet row coordinate",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


@pytest.mark.parametrize(
    "reference",
    [
        "",
        "A0",
        "A01",
        "a1",
        "$A$1",
        "1A",
        "AAAA1",
        "A-1",
        "A1:B2",
    ],
)
def test_invalid_cell_coordinates_rejected(
    capture,
    reference,
):
    content = _worksheet(
        _row(1, _cell(reference))
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet cell coordinate",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_missing_row_coordinate_rejected(capture):
    content = _worksheet(
        "<row>" + _cell("A1") + "</row>"
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet row coordinate",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_missing_cell_coordinate_rejected(capture):
    content = _worksheet(
        _row(1, "<c/>")
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet cell coordinate",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_row_cell_coordinate_mismatch_rejected(
    capture,
):
    content = _worksheet(
        _row(1, _cell("A2"))
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="cell and row coordinates disagree",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_excel_row_limit_rejected(capture):
    content = _worksheet(
        _header()
        + _row(1048577)
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="row coordinate exceeds Excel limits",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_excel_column_limit_rejected(capture):
    content = _worksheet(
        _row(1, _cell("XFE1"))
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="column coordinate exceeds Excel limits",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_exact_row_limit_accepted(capture):
    content = _worksheet(
        _header() + _row(4)
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content)),
        limits=MetadataLimits(max_rows=3),
    )

    assert evidence.worksheets[0].data_row_count == 3


def test_row_limit_exceeded(capture):
    content = _worksheet(
        _header() + _row(5)
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="row limit",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content)),
            limits=MetadataLimits(max_rows=3),
        )


def test_exact_column_limit_accepted(capture):
    evidence = verify_excel_worksheet_coordinates(
        capture(
            _archive_bytes(
                _worksheet(_header())
            )
        ),
        limits=MetadataLimits(max_columns=2),
    )

    assert evidence.worksheets[0].header_width == 2


def test_column_limit_exceeded(capture):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="column limit",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(
                    _worksheet(_header())
                )
            ),
            limits=MetadataLimits(max_columns=1),
        )


def test_exact_cell_limit_accepted(capture):
    content = _worksheet(
        _header() + _row(4)
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content)),
        limits=MetadataLimits(max_cells=6),
    )

    assert evidence.data_cell_count == 6


def test_cell_limit_exceeded(capture):
    content = _worksheet(
        _header() + _row(4)
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="cell limit",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content)),
            limits=MetadataLimits(max_cells=5),
        )


def test_aggregate_workbook_cell_limit(capture):
    content = _worksheet(
        _header() + _row(4)
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="total cell limit",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(content, content)
            ),
            limits=MetadataLimits(max_cells=11),
        )


def test_exact_aggregate_cell_limit_accepted(capture):
    content = _worksheet(
        _header() + _row(4)
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(
            _archive_bytes(content, content)
        ),
        limits=MetadataLimits(max_cells=12),
    )

    assert evidence.data_cell_count == 12


def test_exact_worksheet_count_limit(capture):
    content = _worksheet(_header())

    evidence = verify_excel_worksheet_coordinates(
        capture(
            _archive_bytes(content, content)
        ),
        max_worksheets=2,
    )

    assert evidence.worksheet_count == 2


def test_worksheet_count_limit_exceeded(capture):
    content = _worksheet(_header())

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="worksheet limit",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(content, content)
            ),
            max_worksheets=1,
        )


def test_missing_worksheet_components_rejected(
    capture,
):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Worksheet components are missing",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes())
        )


def test_formula_header_rejected(capture):
    content = _worksheet(
        _row(
            1,
            '<c r="A1"><f>1+1</f><v>2</v></c>',
        )
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Formula-based worksheet headers",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_data_formula_coordinates_accepted(capture):
    content = _worksheet(
        _header()
        + _row(
            2,
            '<c r="A2"><f>1+1</f><v>2</v></c>',
        )
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content))
    )

    assert evidence.data_cell_count == 2


def test_invalid_worksheet_root_rejected(capture):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet document",
    ):
        verify_excel_worksheet_coordinates(
            capture(
                _archive_bytes(b"<invalid/>")
            )
        )


def test_duplicate_sheet_data_rejected(capture):
    content = (
        f'<worksheet xmlns="{SHEET_NS}">'
        f'<sheetData>{_header()}</sheetData>'
        f'<sheetData/>'
        f'</worksheet>'
    ).encode("utf-8")

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet data structure",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_row_outside_sheet_data_rejected(capture):
    content = (
        f'<worksheet xmlns="{SHEET_NS}">'
        f'{_header()}'
        f'</worksheet>'
    ).encode("utf-8")

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet row structure",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_cell_outside_row_rejected(capture):
    content = _worksheet(_cell("A1"))

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet cell structure",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_unsupported_sheet_data_child_rejected(
    capture,
):
    content = _worksheet(
        _header() + "<unsupported/>"
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Unsupported worksheet data structure",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_xml_security_prerequisite_enforced(capture):
    content = (
        b"<!DOCTYPE worksheet>"
        + _worksheet(_header())
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="XML security verification failed",
    ):
        verify_excel_worksheet_coordinates(
            capture(_archive_bytes(content))
        )


def test_archive_security_prerequisite_enforced(
    capture,
):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="XML security verification failed",
    ):
        verify_excel_worksheet_coordinates(
            capture(b"invalid archive")
        )


@pytest.mark.parametrize(
    "value",
    [0, -1, True, False, 1.5, "64", None],
)
def test_invalid_worksheet_limits(capture, value):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet count limit",
    ):
        verify_excel_worksheet_coordinates(
            capture(_real_workbook()),
            max_worksheets=value,
        )


def test_invalid_metadata_limits_object(capture):
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Invalid worksheet resource limits",
    ):
        verify_excel_worksheet_coordinates(
            capture(_real_workbook()),
            limits=None,
        )


def test_unverified_content_rejected():
    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Verified file content is required",
    ):
        verify_excel_worksheet_coordinates(
            b"unverified"
        )


def test_non_excel_content_rejected(capture):
    captured = capture(
        b"id,name\n1,Synthetic\n",
        source_type="csv",
    )

    with pytest.raises(
        ExcelWorksheetCoordinateError,
        match="Excel content is required",
    ):
        verify_excel_worksheet_coordinates(
            captured
        )


def test_repeat_verification_is_consistent(capture):
    captured = capture(_real_workbook())

    assert (
        verify_excel_worksheet_coordinates(captured)
        == verify_excel_worksheet_coordinates(captured)
    )


def test_source_change_does_not_change_evidence(
    capture,
):
    captured = capture(_real_workbook())

    expected = verify_excel_worksheet_coordinates(
        captured
    )

    captured.evidence.resolved_path.write_bytes(
        b"replacement"
    )

    assert (
        verify_excel_worksheet_coordinates(captured)
        == expected
    )


def test_source_removal_does_not_prevent_verification(
    capture,
):
    captured = capture(_real_workbook())

    expected = verify_excel_worksheet_coordinates(
        captured
    )

    captured.evidence.resolved_path.unlink()

    assert (
        verify_excel_worksheet_coordinates(captured)
        == expected
    )


def test_evidence_is_immutable(capture):
    evidence = verify_excel_worksheet_coordinates(
        capture(_real_workbook())
    )

    with pytest.raises(FrozenInstanceError):
        evidence.worksheets = ()

    with pytest.raises(FrozenInstanceError):
        evidence.worksheets[0].header_width = 999


def test_evidence_does_not_retain_cell_values(capture):
    content = _worksheet(
        _row(
            1,
            _cell("A1", "SENSITIVE_TEST_VALUE"),
        )
    )

    evidence = verify_excel_worksheet_coordinates(
        capture(_archive_bytes(content))
    )

    sheet = evidence.worksheets[0]

    assert set(vars(sheet)) == {
        "member_name",
        "header_width",
        "maximum_row",
        "maximum_column",
        "explicit_cell_count",
    }

    assert "SENSITIVE_TEST_VALUE" not in repr(evidence)
    assert "SENSITIVE_TEST_VALUE" not in repr(sheet)


def test_errors_are_sanitized(capture):
    content = _worksheet(
        _row(
            1,
            _cell("SENSITIVE_TEST_VALUE"),
        )
    )

    captured = capture(_archive_bytes(content))

    with pytest.raises(
        ExcelWorksheetCoordinateError
    ) as exc:
        verify_excel_worksheet_coordinates(
            captured
        )

    assert "SENSITIVE_TEST_VALUE" not in str(
        exc.value
    )

    assert str(
        captured.evidence.resolved_path
    ) not in str(exc.value)


def test_verification_does_not_modify_source(capture):
    content = _real_workbook()
    captured = capture(content)

    source = captured.evidence.resolved_path
    before = source.stat()

    verify_excel_worksheet_coordinates(captured)

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns


def test_verification_does_not_extract_files(capture):
    captured = capture(_real_workbook())

    root = captured.evidence.resolved_path.parent

    before = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    verify_excel_worksheet_coordinates(captured)

    after = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    assert before == after
