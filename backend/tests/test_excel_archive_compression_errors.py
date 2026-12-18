"""Regression tests for sanitized Excel decompression errors."""

import io
import struct
import zlib

from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services.verified_file_reading import (
    acquire_verified_file,
)
from app.services.excel_archive_safety import (
    ExcelArchiveSafetyError,
    verify_excel_archive,
)


TARGET_MEMBER = "xl/workbook.xml"

SAFE_ERROR = (
    "Excel archive could not be safely verified."
)


@pytest.fixture
def capture(tmp_path):
    base = tmp_path.resolve() / "projects"
    base.mkdir()

    project_id = uuid4()
    root = base / str(project_id)
    root.mkdir()

    def create(content):
        source = root / "synthetic.xlsx"
        source.write_bytes(content)

        binding = FileScopeBinding(
            project_id=project_id,
            data_source_id=uuid4(),
            source_type="excel",
            registered_file_name=source.name,
        )

        return acquire_verified_file(
            base,
            binding,
            source.name,
        )

    return create


def _valid_archive():
    """Create a synthetic archive for archive-level tests."""

    stream = io.BytesIO()

    members = {
        "[Content_Types].xml": b"<Types/>",
        "_rels/.rels": b"<Relationships/>",
        "xl/workbook.xml": b"<workbook/>",
        "xl/_rels/workbook.xml.rels": (
            b"<Relationships/>"
        ),
    }

    with ZipFile(
        stream,
        mode="w",
        compression=ZIP_DEFLATED,
    ) as archive:

        for name, value in members.items():
            archive.writestr(name, value)

    return stream.getvalue()


def _corrupt_deflate_stream(content):
    """Insert an invalid DEFLATE block type."""

    modified = bytearray(content)

    with ZipFile(
        io.BytesIO(content),
        mode="r",
    ) as archive:

        member = archive.getinfo(
            TARGET_MEMBER
        )

        assert member.compress_type == ZIP_DEFLATED
        assert member.compress_size > 0

        offset = member.header_offset

    assert modified[offset:offset + 4] == (
        b"PK\x03\x04"
    )

    name_length, extra_length = (
        struct.unpack_from(
            "<HH",
            modified,
            offset + 26,
        )
    )

    data_offset = (
        offset
        + 30
        + name_length
        + extra_length
    )

    # DEFLATE BTYPE=3 is reserved and invalid.
    modified[data_offset] = (
        (modified[data_offset] & 0xF8)
        | 0x07
    )

    return bytes(modified)


def test_valid_compressed_archive_accepted(capture):
    evidence = verify_excel_archive(
        capture(_valid_archive())
    )

    assert evidence.member_count == 4
    assert evidence.uncompressed_bytes > 0


def test_fixture_produces_real_zlib_error():
    content = _corrupt_deflate_stream(
        _valid_archive()
    )

    with ZipFile(
        io.BytesIO(content),
        mode="r",
    ) as archive:

        with pytest.raises(zlib.error):
            archive.read(TARGET_MEMBER)


def test_malformed_compression_rejected(capture):
    content = _corrupt_deflate_stream(
        _valid_archive()
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
    ) as exc:

        verify_excel_archive(
            capture(content)
        )

    assert str(exc.value) == SAFE_ERROR


def test_malformed_compression_error_hides_path(
    capture,
):
    captured = capture(
        _corrupt_deflate_stream(
            _valid_archive()
        )
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
    ) as exc:

        verify_excel_archive(captured)

    assert str(
        captured.evidence.resolved_path
    ) not in str(exc.value)

    assert TARGET_MEMBER not in str(exc.value)


def test_compression_exception_context_suppressed(
    capture,
):
    captured = capture(
        _corrupt_deflate_stream(
            _valid_archive()
        )
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
    ) as exc:

        verify_excel_archive(captured)

    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__ is True


@pytest.mark.parametrize(
    "message",
    [
        "SYNTHETIC_PRIVATE_VALUE",
        "SYNTHETIC_INTERNAL_PATH",
        "SYNTHETIC_DECOMPRESSION_DETAIL",
    ],
)
def test_injected_compression_errors_sanitized(
    capture,
    monkeypatch,
    message,
):
    captured = capture(
        _valid_archive()
    )

    def fail(*args, **kwargs):
        raise zlib.error(message)

    monkeypatch.setattr(
        ZipFile,
        "open",
        fail,
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
    ) as exc:

        verify_excel_archive(captured)

    assert str(exc.value) == SAFE_ERROR
    assert message not in str(exc.value)


def test_malformed_archive_source_not_modified(
    capture,
):
    content = _corrupt_deflate_stream(
        _valid_archive()
    )

    captured = capture(content)

    source = captured.evidence.resolved_path
    before = source.stat()

    with pytest.raises(
        ExcelArchiveSafetyError,
    ):
        verify_excel_archive(captured)

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns


def test_malformed_archive_not_extracted(capture):
    captured = capture(
        _corrupt_deflate_stream(
            _valid_archive()
        )
    )

    root = captured.evidence.resolved_path.parent

    before = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
    ):
        verify_excel_archive(captured)

    after = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    assert before == after
