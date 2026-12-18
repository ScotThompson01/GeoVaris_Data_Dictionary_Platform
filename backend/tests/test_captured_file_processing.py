from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from openpyxl import Workbook

from app.services.captured_file_processing import (
    CapturedFileProcessingError,
    process_captured_file,
)
from app.services.discovery_scope_verification import FileScopeBinding
from app.services.verified_file_reading import acquire_verified_file


def capture(tmp_path, name, content):
    project_id = uuid4()
    root = tmp_path / str(project_id)
    root.mkdir()

    path = root / name
    path.write_bytes(content)

    binding = FileScopeBinding(
        project_id=project_id,
        data_source_id=uuid4(),
        source_type="csv" if name.endswith(".csv") else "excel",
        registered_file_name=name,
    )

    captured = acquire_verified_file(
        tmp_path, binding, name
    )

    return captured, path


def workbook_bytes(rows, second_sheet=False):
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Customers"

    for row in rows:
        worksheet.append(row)

    if second_sheet:
        other = workbook.create_sheet("Orders")
        other.append(["order_id"])
        other.append([100])

    stream = BytesIO()
    workbook.save(stream)
    workbook.close()

    return stream.getvalue()


def test_csv_padded_headers(tmp_path):
    captured, _ = capture(
        tmp_path,
        "customers.csv",
        b" id , name \n1,Alice\n2,Bob\n",
    )

    result, = process_captured_file(captured)

    assert result.discovered.row_count == 2
    assert [f.field_name for f in result.discovered.fields] == [
        "id", "name"
    ]

    profile = result.profiles[0]
    assert profile.null_count == 0
    assert profile.distinct_count == 2
    assert profile.minimum_value == "1"
    assert profile.maximum_value == "2"


def test_csv_uses_original_capture_after_replacement(tmp_path):
    captured, path = capture(
        tmp_path, "customers.csv", b"id\n1\n2\n"
    )

    path.write_bytes(b"other\n99\n")

    result, = process_captured_file(captured)

    assert result.discovered.fields[0].field_name == "id"
    assert result.profiles[0].maximum_value == "2"


def test_csv_uses_capture_after_source_removed(tmp_path):
    captured, path = capture(
        tmp_path, "customers.csv", b"id\n1\n"
    )

    path.unlink()

    result, = process_captured_file(captured)

    assert result.discovered.row_count == 1


def test_csv_null_statistics(tmp_path):
    captured, _ = capture(
        tmp_path,
        "customers.csv",
        b"id,name\n1,Alice\n2,\n3,Alice\n",
    )

    result, = process_captured_file(captured)
    profile = result.profiles[1]

    assert profile.null_count == 1
    assert profile.null_percentage == Decimal("33.3333")
    assert profile.distinct_count == 1
    assert result.discovered.fields[1].is_nullable


def test_csv_header_only(tmp_path):
    captured, _ = capture(
        tmp_path, "customers.csv", b"id,name\n"
    )

    result, = process_captured_file(captured)

    assert result.discovered.row_count == 0
    assert len(result.profiles) == 2
    assert result.profiles[0].null_percentage == 0


@pytest.mark.parametrize("content", [
    b"id,name\n1\n",
    b"id,name\n1,Alice,extra\n",
    b"id,id\n1,2\n",
    b"id,\n1,2\n",
    b"id\n\n",
    b'id,name\n1,"unclosed\n',
    b"id\n\x00\n",
    b"id\n\xff\n",
])
def test_invalid_csv_rejected(tmp_path, content):
    captured, _ = capture(
        tmp_path, "customers.csv", content
    )

    with pytest.raises(CapturedFileProcessingError):
        process_captured_file(captured)


def test_csv_quoted_multiline_field(tmp_path):
    captured, _ = capture(
        tmp_path,
        "customers.csv",
        b'id,description\n1,"line one\nline two"\n',
    )

    result, = process_captured_file(captured)

    assert result.discovered.row_count == 1
    assert result.profiles[1].minimum_value == "line one\nline two"


def test_excel_multiple_worksheets(tmp_path):
    captured, _ = capture(
        tmp_path,
        "customers.xlsx",
        workbook_bytes(
            [["id", "name"], [1, "Alice"], [2, "Bob"]],
            second_sheet=True,
        ),
    )

    results = process_captured_file(captured)

    assert len(results) == 2
    assert results[0].discovered.object_name == "Customers"
    assert results[1].discovered.object_name == "Orders"
    assert results[0].profiles[0].maximum_value == "2"
    assert results[1].profiles[0].maximum_value == "100"


def test_excel_source_removed_after_capture(tmp_path):
    captured, path = capture(
        tmp_path,
        "customers.xlsx",
        workbook_bytes([["id"], [1], [2]]),
    )

    path.unlink()

    result, = process_captured_file(captured)

    assert result.discovered.row_count == 2


def test_excel_padded_headers(tmp_path):
    captured, _ = capture(
        tmp_path,
        "customers.xlsx",
        workbook_bytes([[" id "], [1], [2]]),
    )

    result, = process_captured_file(captured)

    assert result.discovered.fields[0].field_name == "id"
    assert result.profiles[0].null_count == 0


def test_excel_whitespace_values(tmp_path):
    captured, _ = capture(
        tmp_path,
        "customers.xlsx",
        workbook_bytes([["id", "name"], [1, "  "], [2, "Bob"]]),
    )

    result, = process_captured_file(captured)

    assert result.profiles[1].null_count == 1
    assert result.discovered.fields[1].is_nullable


def test_excel_sparse_rows(tmp_path):
    captured, _ = capture(
        tmp_path,
        "customers.xlsx",
        workbook_bytes([["id"], [1], [None], [3]]),
    )

    result, = process_captured_file(captured)

    assert result.discovered.row_count == 3
    assert result.profiles[0].null_count == 1


@pytest.mark.parametrize("rows", [
    [["id", "id"], [1, 2]],
    [["id", None, "name"], [1, 2, 3]],
    [["id"], [1, 2]],
    [["=1+1"], [1]],
])
def test_invalid_excel_rejected(tmp_path, rows):
    captured, _ = capture(
        tmp_path,
        "customers.xlsx",
        workbook_bytes(rows),
    )

    with pytest.raises(CapturedFileProcessingError):
        process_captured_file(captured)


def test_invalid_archive_rejected(tmp_path):
    captured, _ = capture(
        tmp_path, "customers.xlsx", b"not a workbook"
    )

    with pytest.raises(CapturedFileProcessingError):
        process_captured_file(captured)


@pytest.mark.parametrize("value", [None, "customers.csv", b"raw"])
def test_unverified_content_rejected(value):
    with pytest.raises(CapturedFileProcessingError):
        process_captured_file(value)


def test_result_repr_excludes_profile_values(tmp_path):
    captured, _ = capture(
        tmp_path,
        "customers.csv",
        b"name\nSyntheticSensitiveValue\n",
    )

    result, = process_captured_file(captured)

    assert "SyntheticSensitiveValue" not in repr(result)
