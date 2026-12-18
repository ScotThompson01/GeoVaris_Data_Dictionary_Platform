"""Structural completeness tests using synthetic captured files."""

from dataclasses import FrozenInstanceError
from uuid import uuid4

import pytest

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services.verified_file_reading import (
    acquire_verified_file,
)
from app.services.file_metadata_completeness import (
    DEFAULT_MAX_COLUMNS,
    DEFAULT_MAX_ROWS,
    DEFAULT_MAX_CELLS,
    MetadataCompletenessError,
    MetadataLimits,
    verify_csv_metadata,
)


@pytest.fixture
def capture(tmp_path):
    base = tmp_path.resolve() / "projects"
    base.mkdir()

    project_id = uuid4()
    root = base / str(project_id)
    root.mkdir()

    def create(content, source_type="csv"):
        suffix = (
            ".csv"
            if source_type == "csv"
            else ".xlsx"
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


def test_default_metadata_limits():
    limits = MetadataLimits()

    assert limits.max_columns == DEFAULT_MAX_COLUMNS == 1024
    assert limits.max_rows == DEFAULT_MAX_ROWS == 250_000
    assert limits.max_cells == DEFAULT_MAX_CELLS == 2_000_000


def test_valid_csv_structure(capture):
    captured = capture(
        b"id,name,status\n1,Alice,ACTIVE\n2,Bob,INACTIVE\n"
    )

    result = verify_csv_metadata(captured)

    assert result.source_type == "csv"
    assert result.object_count == 1
    assert result.field_count == 3
    assert result.row_count == 2
    assert result.cell_count == 6

    obj = result.objects[0]

    assert obj.object_type == "file"
    assert obj.object_name == "synthetic.csv"
    assert obj.native_name == "synthetic.csv"
    assert obj.field_names == ("id", "name", "status")
    assert obj.column_count == 3
    assert obj.row_count == 2
    assert obj.cell_count == 6


def test_padded_headers_normalized(capture):
    result = verify_csv_metadata(
        capture(b" id , name , status \n1,Alice,ACTIVE\n")
    )

    assert result.objects[0].field_names == (
        "id", "name", "status"
    )

    assert result.row_count == 1


def test_header_order_preserved(capture):
    result = verify_csv_metadata(
        capture(b"z,a,m\n1,2,3\n")
    )

    assert result.objects[0].field_names == (
        "z", "a", "m"
    )


def test_utf8_bom_accepted(capture):
    result = verify_csv_metadata(
        capture(b"\xef\xbb\xbfid,name\n1,Alice\n")
    )

    assert result.objects[0].field_names == (
        "id", "name"
    )


def test_unicode_headers_accepted(capture):
    result = verify_csv_metadata(
        capture("id,caf\u00e9\n1,Example\n".encode("utf-8"))
    )

    assert result.objects[0].field_names == (
        "id", "caf\u00e9"
    )


def test_header_only_file_accepted(capture):
    result = verify_csv_metadata(
        capture(b"id,name,status\n")
    )

    assert result.field_count == 3
    assert result.row_count == 0
    assert result.cell_count == 0


def test_single_column_accepted(capture):
    result = verify_csv_metadata(
        capture(b"id\n1\n2\n")
    )

    assert result.field_count == 1
    assert result.row_count == 2


def test_missing_values_are_structurally_valid(capture):
    result = verify_csv_metadata(
        capture(b"id,name,status\n1,,ACTIVE\n2,Bob,\n")
    )

    assert result.field_count == 3
    assert result.row_count == 2
    assert result.cell_count == 6


def test_all_empty_field_values_accepted(capture):
    result = verify_csv_metadata(
        capture(b"id,name,status\n,,\n")
    )

    assert result.row_count == 1
    assert result.cell_count == 3


def test_quoted_empty_field_accepted(capture):
    result = verify_csv_metadata(
        capture(b'id,name\n1,""\n')
    )

    assert result.row_count == 1


def test_quoted_delimiter_accepted(capture):
    result = verify_csv_metadata(
        capture(b'id,name\n1,"Smith, Alice"\n')
    )

    assert result.field_count == 2
    assert result.row_count == 1


def test_escaped_quotes_accepted(capture):
    result = verify_csv_metadata(
        capture(b'id,name\n1,"A ""quoted"" value"\n')
    )

    assert result.row_count == 1


def test_multiline_quoted_value_accepted(capture):
    result = verify_csv_metadata(
        capture(b'id,notes\n1,"line one\nline two"\n')
    )

    assert result.row_count == 1
    assert result.cell_count == 2


@pytest.mark.parametrize(
    "content",
    [
        b"id,name\r\n1,Alice\r\n",
        b"id,name\n1,Alice\n",
        b"id,name\n1,Alice",
    ],
)
def test_line_endings_accepted(capture, content):
    result = verify_csv_metadata(capture(content))

    assert result.row_count == 1
    assert result.field_count == 2


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"\n",
        b"\xef\xbb\xbf",
    ],
)
def test_missing_header_rejected(capture, content):
    with pytest.raises(MetadataCompletenessError):
        verify_csv_metadata(capture(content))


@pytest.mark.parametrize(
    "content",
    [
        b"id,\n1,Alice\n",
        b",name\n1,Alice\n",
        b"id,   \n1,Alice\n",
        b",,\n1,2,3\n",
    ],
)
def test_blank_headers_rejected(capture, content):
    with pytest.raises(
        MetadataCompletenessError,
        match="blank column names",
    ):
        verify_csv_metadata(capture(content))


@pytest.mark.parametrize(
    "content",
    [
        b"id,id\n1,2\n",
        b"id, id \n1,2\n",
        b" name ,name\n1,2\n",
    ],
)
def test_duplicate_headers_rejected(capture, content):
    with pytest.raises(
        MetadataCompletenessError,
        match="duplicate column names",
    ):
        verify_csv_metadata(capture(content))


def test_case_distinct_headers_preserved(capture):
    result = verify_csv_metadata(
        capture(b"ID,id\n1,2\n")
    )

    assert result.objects[0].field_names == (
        "ID", "id"
    )


@pytest.mark.parametrize(
    "content",
    [
        b"id,na\x00me\n1,Alice\n",
        b"id,na\tme\n1,Alice\n",
        b'id,"na\nme"\n1,Alice\n',
        b"id,na\x7fme\n1,Alice\n",
    ],
)
def test_invalid_header_characters_rejected(
    capture,
    content,
):
    with pytest.raises(
        MetadataCompletenessError,
        match="invalid column names",
    ):
        verify_csv_metadata(capture(content))


@pytest.mark.parametrize(
    "content",
    [
        b"id,name\n1\n",
        b"id,name\n1,Alice,EXTRA\n",
        b"id,name\n1,Alice\n2\n",
        b"id,name\n1,Alice\n2,Bob,EXTRA\n",
        b"id,name\n1,Alice\n\n2,Bob\n",
    ],
)
def test_inconsistent_row_width_rejected(
    capture,
    content,
):
    with pytest.raises(
        MetadataCompletenessError,
        match="inconsistent row width",
    ):
        verify_csv_metadata(capture(content))


@pytest.mark.parametrize(
    "content",
    [
        b'id,name\n1,"unclosed\n',
        b'id,name\n1,"Alice"x\n',
    ],
)
def test_malformed_quoting_rejected(capture, content):
    with pytest.raises(
        MetadataCompletenessError,
        match="CSV structure could not be verified",
    ):
        verify_csv_metadata(capture(content))


def test_invalid_utf8_rejected(capture):
    with pytest.raises(
        MetadataCompletenessError,
        match="CSV structure could not be verified",
    ):
        verify_csv_metadata(
            capture(b"id,name\n1,\xff\n")
        )


def test_null_byte_in_value_rejected(capture):
    with pytest.raises(
        MetadataCompletenessError,
        match="invalid CSV content",
    ):
        verify_csv_metadata(
            capture(b"id,name\n1,Ali\x00ce\n")
        )


def test_exact_column_limit_accepted(capture):
    result = verify_csv_metadata(
        capture(b"a,b,c\n1,2,3\n"),
        limits=MetadataLimits(max_columns=3),
    )

    assert result.field_count == 3


def test_column_limit_exceeded(capture):
    with pytest.raises(
        MetadataCompletenessError,
        match="column limit",
    ):
        verify_csv_metadata(
            capture(b"a,b,c\n1,2,3\n"),
            limits=MetadataLimits(max_columns=2),
        )


def test_exact_row_limit_accepted(capture):
    result = verify_csv_metadata(
        capture(b"id\n1\n2\n"),
        limits=MetadataLimits(max_rows=2),
    )

    assert result.row_count == 2


def test_row_limit_exceeded(capture):
    with pytest.raises(
        MetadataCompletenessError,
        match="row limit",
    ):
        verify_csv_metadata(
            capture(b"id\n1\n2\n"),
            limits=MetadataLimits(max_rows=1),
        )


def test_exact_cell_limit_accepted(capture):
    result = verify_csv_metadata(
        capture(b"a,b\n1,2\n3,4\n"),
        limits=MetadataLimits(max_cells=4),
    )

    assert result.cell_count == 4


def test_cell_limit_exceeded(capture):
    with pytest.raises(
        MetadataCompletenessError,
        match="cell limit",
    ):
        verify_csv_metadata(
            capture(b"a,b\n1,2\n3,4\n"),
            limits=MetadataLimits(max_cells=3),
        )


@pytest.mark.parametrize(
    "attribute",
    ["max_columns", "max_rows", "max_cells"],
)
@pytest.mark.parametrize(
    "value",
    [0, -1, True, False, 1.5, "100", None],
)
def test_invalid_metadata_limits(attribute, value):
    with pytest.raises(
        MetadataCompletenessError,
        match="Invalid metadata resource limit",
    ):
        MetadataLimits(**{attribute: value})


def test_invalid_limits_object_rejected(capture):
    with pytest.raises(
        MetadataCompletenessError,
        match="Invalid metadata resource limits",
    ):
        verify_csv_metadata(
            capture(b"id\n1\n"),
            limits=None,
        )


def test_non_csv_content_rejected(capture):
    captured = capture(
        b"synthetic binary",
        source_type="excel",
    )

    with pytest.raises(
        MetadataCompletenessError,
        match="CSV content is required",
    ):
        verify_csv_metadata(captured)


def test_repeat_verification_is_consistent(capture):
    captured = capture(
        b"id,name\n1,Alice\n2,Bob\n"
    )

    first = verify_csv_metadata(captured)
    second = verify_csv_metadata(captured)

    assert first == second


def test_source_change_does_not_change_metadata(capture):
    captured = capture(b"id,name\n1,Alice\n")

    captured.evidence.resolved_path.write_bytes(
        b"id,status,extra\n1,ACTIVE,1\n"
    )

    result = verify_csv_metadata(captured)

    assert result.objects[0].field_names == (
        "id", "name"
    )

    assert result.row_count == 1


def test_source_removal_does_not_prevent_verification(
    capture,
):
    captured = capture(b"id,name\n1,Alice\n")

    captured.evidence.resolved_path.unlink()

    result = verify_csv_metadata(captured)

    assert result.field_count == 2
    assert result.row_count == 1


def test_metadata_result_is_immutable(capture):
    result = verify_csv_metadata(
        capture(b"id,name\n1,Alice\n")
    )

    with pytest.raises(FrozenInstanceError):
        result.source_type = "other"

    with pytest.raises(FrozenInstanceError):
        result.objects[0].row_count = 999


def test_raw_values_not_retained_in_metadata(capture):
    result = verify_csv_metadata(
        capture(b"id,name\n1,SENSITIVE_TEST_VALUE\n")
    )

    assert set(vars(result)) == {
        "source_type",
        "objects",
    }

    assert set(vars(result.objects[0])) == {
        "object_type",
        "object_name",
        "native_name",
        "field_names",
        "row_count",
    }

    assert "SENSITIVE_TEST_VALUE" not in repr(result)


def test_metadata_repr_hides_sensitive_names(capture):
    result = verify_csv_metadata(
        capture(b"id,SENSITIVE_HEADER\n1,Example\n")
    )

    assert "SENSITIVE_HEADER" not in repr(result)
    assert "SENSITIVE_HEADER" not in repr(result.objects[0])
    assert "synthetic.csv" not in repr(result.objects[0])


def test_structural_errors_are_sanitized(capture):
    captured = capture(
        b"id,name\n1,SENSITIVE_TEST_VALUE,EXTRA\n"
    )

    with pytest.raises(MetadataCompletenessError) as exc:
        verify_csv_metadata(captured)

    assert "SENSITIVE_TEST_VALUE" not in str(exc.value)
    assert str(captured.evidence.resolved_path) not in str(
        exc.value
    )


def test_verification_does_not_modify_source(capture):
    content = b"id,name\n1,Alice\n"
    captured = capture(content)

    source = captured.evidence.resolved_path
    before = source.stat()

    verify_csv_metadata(captured)

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns
