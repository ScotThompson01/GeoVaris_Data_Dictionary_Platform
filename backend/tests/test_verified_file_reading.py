"""Tests for bounded, verified project file acquisition.

These tests target the isolated Linux validation environment.
All source files are synthetic.
"""

import csv
import os
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from uuid import uuid4

import pytest

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services import verified_file_reading as reading
from app.services.verified_file_reading import (
    DEFAULT_MAX_FILE_BYTES,
    VerifiedFileReadError,
    acquire_verified_file,
)


@pytest.fixture
def registered_file(tmp_path):
    base = tmp_path.resolve() / "projects"
    base.mkdir()

    project_id = uuid4()
    root = base / str(project_id)
    root.mkdir()

    source = root / "customers.csv"

    content = b"id,name\n1,Example\n2,Test\n"

    source.write_bytes(content)

    binding = FileScopeBinding(
        project_id=project_id,
        data_source_id=uuid4(),
        source_type="csv",
        registered_file_name=source.name,
    )

    return base, root, source, binding, content


def test_default_acquisition_limit():
    assert DEFAULT_MAX_FILE_BYTES == 32 * 1024 * 1024


def test_registered_content_acquired(registered_file):
    base, _, source, binding, content = registered_file

    captured = acquire_verified_file(
        base, binding, source.name
    )

    assert captured.content == content
    assert captured.size == len(content)
    assert captured.source_type == "csv"
    assert captured.file_name == source.name
    assert captured.evidence.resolved_path == source


def test_captured_content_is_immutable(registered_file):
    base, _, source, binding, _ = registered_file

    captured = acquire_verified_file(
        base, binding, source.name
    )

    assert isinstance(captured.content, bytes)

    with pytest.raises(FrozenInstanceError):
        captured.content = b"replacement"


def test_independent_binary_streams(registered_file):
    base, _, source, binding, content = registered_file

    captured = acquire_verified_file(
        base, binding, source.name
    )

    with captured.open_binary() as first:
        with captured.open_binary() as second:
            assert first.read(3) == content[:3]
            assert second.tell() == 0
            assert second.read() == content
            assert first.read() == content[3:]


def test_stream_modification_does_not_change_capture(
    registered_file,
):
    base, _, source, binding, content = registered_file

    captured = acquire_verified_file(
        base, binding, source.name
    )

    with captured.open_binary() as stream:
        stream.write(b"modified")

    assert captured.content == content

    with captured.open_binary() as stream:
        assert stream.read() == content


def test_independent_csv_readers(registered_file):
    base, _, source, binding, _ = registered_file

    captured = acquire_verified_file(
        base, binding, source.name
    )

    with captured.open_csv_text() as first:
        discovery_rows = list(csv.DictReader(first))

    with captured.open_csv_text() as second:
        profiling_rows = list(csv.DictReader(second))

    assert discovery_rows == profiling_rows
    assert len(discovery_rows) == 2


def test_utf8_bom_supported(registered_file):
    base, _, source, binding, _ = registered_file

    source.write_bytes(
        b"\xef\xbb\xbfid,name\r\n1,Example\r\n"
    )

    captured = acquire_verified_file(
        base, binding, source.name
    )

    with captured.open_csv_text() as stream:
        reader = csv.DictReader(stream)
        assert reader.fieldnames == ["id", "name"]
        assert list(reader) == [
            {"id": "1", "name": "Example"}
        ]


def test_source_update_does_not_change_capture(
    registered_file,
):
    base, _, source, binding, content = registered_file

    captured = acquire_verified_file(
        base, binding, source.name
    )

    source.write_bytes(b"id,status\n9,ACTIVE\n")

    assert captured.content == content

    with captured.open_binary() as stream:
        assert stream.read() == content


def test_source_removal_does_not_change_capture(
    registered_file,
):
    base, _, source, binding, content = registered_file

    captured = acquire_verified_file(
        base, binding, source.name
    )

    source.unlink()

    with captured.open_binary() as stream:
        assert stream.read() == content


def test_exact_size_limit_accepted(registered_file):
    base, _, source, binding, content = registered_file

    captured = acquire_verified_file(
        base,
        binding,
        source.name,
        max_bytes=len(content),
    )

    assert captured.size == len(content)


def test_oversized_source_rejected(registered_file):
    base, _, source, binding, content = registered_file

    with pytest.raises(
        VerifiedFileReadError,
        match="acquisition limit",
    ):
        acquire_verified_file(
            base,
            binding,
            source.name,
            max_bytes=len(content) - 1,
        )


@pytest.mark.parametrize(
    "limit",
    [0, -1, True, False, 1.5, "100", None],
)
def test_invalid_acquisition_limits(
    registered_file,
    limit,
):
    base, _, source, binding, _ = registered_file

    with pytest.raises(
        VerifiedFileReadError,
        match="Invalid file acquisition limit",
    ):
        acquire_verified_file(
            base,
            binding,
            source.name,
            max_bytes=limit,
        )


def test_empty_file_acquisition(registered_file):
    base, _, source, binding, _ = registered_file

    source.write_bytes(b"")

    captured = acquire_verified_file(
        base, binding, source.name
    )

    assert captured.content == b""
    assert captured.size == 0


def test_multiple_read_chunks(registered_file):
    base, _, source, binding, _ = registered_file

    content = b"x" * (
        reading.READ_CHUNK_BYTES * 2 + 17
    )

    source.write_bytes(content)

    captured = acquire_verified_file(
        base, binding, source.name
    )

    assert captured.content == content


def test_missing_file_rejected(registered_file):
    base, _, source, binding, _ = registered_file

    source.unlink()

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_filename_substitution_rejected(
    registered_file,
):
    base, root, _, binding, _ = registered_file

    other = root / "other.csv"
    other.write_bytes(b"id\n2\n")

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, other.name
        )


def test_cross_project_file_rejected(
    registered_file,
):
    base, _, _, binding, _ = registered_file

    other_root = base / str(uuid4())
    other_root.mkdir()

    other = other_root / "restricted.csv"
    other.write_bytes(b"id\n9\n")

    altered = replace(
        binding,
        registered_file_name=other.name,
    )

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, altered, other.name
        )


def test_symlink_rejected(registered_file):
    base, root, source, binding, _ = registered_file

    other = root / "other.csv"
    other.write_bytes(b"id\n2\n")

    source.unlink()
    source.symlink_to(other)

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_hard_link_rejected(registered_file):
    base, root, source, binding, _ = registered_file

    os.link(source, root / "alias.csv")

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_directory_rejected(registered_file):
    base, _, source, binding, _ = registered_file

    source.unlink()
    source.mkdir()

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_named_pipe_rejected(registered_file):
    base, _, source, binding, _ = registered_file

    source.unlink()
    os.mkfifo(source)

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_excel_binary_capture(registered_file):
    base, root, _, binding, _ = registered_file

    source = root / "customers.xlsx"
    source.write_bytes(b"synthetic binary content")

    altered = replace(
        binding,
        source_type="excel",
        registered_file_name=source.name,
    )

    captured = acquire_verified_file(
        base, altered, source.name
    )

    with captured.open_binary() as stream:
        assert stream.read() == source.read_bytes()

    with pytest.raises(
        VerifiedFileReadError,
        match="CSV content is required",
    ):
        captured.open_csv_text()


def test_source_growth_during_read_rejected(
    registered_file,
    monkeypatch,
):
    base, _, source, binding, content = registered_file

    original = reading._read_bounded

    def growing_read(descriptor, max_bytes):
        with source.open("ab") as stream:
            stream.write(b"additional content")

        return original(descriptor, max_bytes)

    monkeypatch.setattr(
        reading,
        "_read_bounded",
        growing_read,
    )

    with pytest.raises(
        VerifiedFileReadError,
        match="acquisition limit",
    ):
        acquire_verified_file(
            base,
            binding,
            source.name,
            max_bytes=len(content),
        )


def test_source_change_during_read_rejected(
    registered_file,
    monkeypatch,
):
    base, _, source, binding, _ = registered_file

    original = reading._read_bounded

    def changing_read(descriptor, max_bytes):
        captured = original(descriptor, max_bytes)
        source.write_bytes(b"id\n9\n")
        return captured

    monkeypatch.setattr(
        reading,
        "_read_bounded",
        changing_read,
    )

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_source_replacement_before_open_rejected(
    registered_file,
    monkeypatch,
):
    base, root, source, binding, content = registered_file

    replacement = root / "replacement.csv"
    replacement.write_bytes(content)

    original = reading._open_directory_chain

    def replacing_open(directory, resources):
        replacement.replace(source)
        return original(directory, resources)

    monkeypatch.setattr(
        reading,
        "_open_directory_chain",
        replacing_open,
    )

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_symlink_substitution_before_open_rejected(
    registered_file,
    monkeypatch,
):
    base, root, source, binding, _ = registered_file

    other = root / "other.csv"
    other.write_bytes(b"id\n9\n")

    original = reading._open_directory_chain

    def replacing_open(directory, resources):
        source.unlink()
        source.symlink_to(other)
        return original(directory, resources)

    monkeypatch.setattr(
        reading,
        "_open_directory_chain",
        replacing_open,
    )

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_directory_symlink_substitution_rejected(
    registered_file,
    monkeypatch,
):
    base, root, source, binding, _ = registered_file

    original = reading._open_directory_chain

    moved = base / "moved-project"

    def replacing_open(directory, resources):
        root.rename(moved)
        root.symlink_to(
            moved,
            target_is_directory=True,
        )

        return original(directory, resources)

    monkeypatch.setattr(
        reading,
        "_open_directory_chain",
        replacing_open,
    )

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_replacement_during_read_rejected(
    registered_file,
    monkeypatch,
):
    base, root, source, binding, content = registered_file

    replacement = root / "replacement.csv"
    replacement.write_bytes(content)

    original = reading._read_bounded

    def replacing_read(descriptor, max_bytes):
        captured = original(descriptor, max_bytes)
        replacement.replace(source)
        return captured

    monkeypatch.setattr(
        reading,
        "_read_bounded",
        replacing_read,
    )

    with pytest.raises(VerifiedFileReadError):
        acquire_verified_file(
            base, binding, source.name
        )


def test_unsupported_platform_fails_closed(
    registered_file,
    monkeypatch,
):
    base, _, source, binding, _ = registered_file

    monkeypatch.setattr(
        reading.sys,
        "platform",
        "win32",
    )

    with pytest.raises(
        VerifiedFileReadError,
        match="Secure file opening is unavailable",
    ):
        acquire_verified_file(
            base, binding, source.name
        )


def test_missing_descriptor_support_fails_closed(
    registered_file,
    monkeypatch,
):
    base, _, source, binding, _ = registered_file

    monkeypatch.setattr(
        reading.os,
        "supports_dir_fd",
        set(),
    )

    with pytest.raises(
        VerifiedFileReadError,
        match="Secure file opening is unavailable",
    ):
        acquire_verified_file(
            base, binding, source.name
        )


def test_read_errors_are_sanitized(
    registered_file,
    monkeypatch,
):
    base, _, source, binding, _ = registered_file

    def failing_read(*args, **kwargs):
        raise OSError(
            "SENSITIVE_SOURCE_CONTENT"
        )

    monkeypatch.setattr(
        reading,
        "_read_bounded",
        failing_read,
    )

    with pytest.raises(VerifiedFileReadError) as exc:
        acquire_verified_file(
            base, binding, source.name
        )

    assert "SENSITIVE_SOURCE_CONTENT" not in str(exc.value)
    assert str(source) not in str(exc.value)


def test_repr_does_not_expose_source_content(
    registered_file,
):
    base, _, source, binding, _ = registered_file

    source.write_bytes(b"SENSITIVE_TEST_VALUE")

    captured = acquire_verified_file(
        base, binding, source.name
    )

    representation = repr(captured)

    assert "SENSITIVE_TEST_VALUE" not in representation
    assert str(source) not in representation
    assert source.name not in representation


def test_descriptors_closed_after_success(
    registered_file,
):
    base, _, source, binding, _ = registered_file

    before = len(
        list(Path("/proc/self/fd").iterdir())
    )

    for _ in range(5):
        acquire_verified_file(
            base, binding, source.name
        )

    after = len(
        list(Path("/proc/self/fd").iterdir())
    )

    assert before == after


def test_descriptors_closed_after_failure(
    registered_file,
    monkeypatch,
):
    base, _, source, binding, _ = registered_file

    def failing_read(*args, **kwargs):
        raise OSError("Synthetic read failure")

    monkeypatch.setattr(
        reading,
        "_read_bounded",
        failing_read,
    )

    before = len(
        list(Path("/proc/self/fd").iterdir())
    )

    for _ in range(5):
        with pytest.raises(VerifiedFileReadError):
            acquire_verified_file(
                base, binding, source.name
            )

    after = len(
        list(Path("/proc/self/fd").iterdir())
    )

    assert before == after


def test_acquisition_does_not_modify_source(
    registered_file,
):
    base, root, source, binding, content = registered_file

    before = source.stat()
    entries = sorted(root.iterdir())

    acquire_verified_file(
        base, binding, source.name
    )

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns
    assert sorted(root.iterdir()) == entries
