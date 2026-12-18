"""Excel archive security tests using synthetic captured files."""

import io
import stat
import struct
import warnings

from dataclasses import FrozenInstanceError
from uuid import uuid4
from zipfile import (
    ZIP_BZIP2,
    ZIP_DEFLATED,
    ZIP_STORED,
    ZipFile,
    ZipInfo,
)

import pytest

from openpyxl import Workbook

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services.verified_file_reading import (
    acquire_verified_file,
)
from app.services.excel_archive_safety import (
    DEFAULT_MAX_ARCHIVE_MEMBERS,
    DEFAULT_MAX_MEMBER_BYTES,
    DEFAULT_MAX_UNCOMPRESSED_BYTES,
    REQUIRED_WORKBOOK_MEMBERS,
    ExcelArchiveEvidence,
    ExcelArchiveLimits,
    ExcelArchiveSafetyError,
    verify_excel_archive,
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

        workbook.save(stream)

        return stream.getvalue()

    finally:
        workbook.close()


def _required_members():
    return [
        (name, b"<synthetic/>")
        for name in sorted(
            REQUIRED_WORKBOOK_MEMBERS
        )
    ]


def _archive_bytes(
    members=None,
    compression=ZIP_DEFLATED,
):
    stream = io.BytesIO()

    if members is None:
        members = _required_members()

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="Duplicate name:",
            category=UserWarning,
        )

        with ZipFile(
            stream,
            mode="w",
            compression=compression,
        ) as archive:
            for name, content in members:
                archive.writestr(
                    name,
                    content,
                )

    return stream.getvalue()


def _mark_encrypted(content):
    """Set the encrypted flag in a synthetic ZIP directory."""

    result = bytearray(content)

    central = result.find(
        b"PK\x01\x02"
    )

    assert central >= 0

    flags = struct.unpack_from(
        "<H",
        result,
        central + 8,
    )[0]

    struct.pack_into(
        "<H",
        result,
        central + 8,
        flags | 1,
    )

    return bytes(result)


def _corrupt_stored_member(content, member_name):
    """Modify stored member bytes without updating its CRC."""

    with ZipFile(io.BytesIO(content)) as archive:
        member = archive.getinfo(member_name)

    assert member.compress_type == ZIP_STORED
    assert member.file_size > 0

    result = bytearray(content)
    offset = member.header_offset

    name_length, extra_length = struct.unpack_from(
        "<HH",
        result,
        offset + 26,
    )

    data_offset = (
        offset
        + 30
        + name_length
        + extra_length
    )

    result[data_offset] ^= 1

    return bytes(result)


def test_default_archive_limits():
    limits = ExcelArchiveLimits()

    assert limits.max_members == (
        DEFAULT_MAX_ARCHIVE_MEMBERS
    ) == 2048

    assert limits.max_member_bytes == (
        DEFAULT_MAX_MEMBER_BYTES
    ) == 32 * 1024 * 1024

    assert limits.max_uncompressed_bytes == (
        DEFAULT_MAX_UNCOMPRESSED_BYTES
    ) == 128 * 1024 * 1024


def test_valid_excel_workbook(capture):
    content = _workbook_bytes()

    evidence = verify_excel_archive(
        capture(content)
    )

    with ZipFile(io.BytesIO(content)) as archive:
        expected_members = len(
            archive.infolist()
        )

        expected_bytes = sum(
            member.file_size
            for member in archive.infolist()
        )

    assert isinstance(
        evidence,
        ExcelArchiveEvidence,
    )

    assert evidence.member_count == expected_members
    assert evidence.uncompressed_bytes == expected_bytes


@pytest.mark.parametrize(
    "compression",
    [ZIP_STORED, ZIP_DEFLATED],
)
def test_supported_compression(capture, compression):
    evidence = verify_excel_archive(
        capture(
            _archive_bytes(
                compression=compression
            )
        )
    )

    assert evidence.member_count == len(
        REQUIRED_WORKBOOK_MEMBERS
    )


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not an archive",
        b"PK\x03\x04",
    ],
)
def test_invalid_archive_rejected(capture, content):
    with pytest.raises(ExcelArchiveSafetyError):
        verify_excel_archive(
            capture(content)
        )


def test_empty_archive_rejected(capture):
    with pytest.raises(
        ExcelArchiveSafetyError,
        match="archive is empty",
    ):
        verify_excel_archive(
            capture(_archive_bytes([]))
        )


@pytest.mark.parametrize(
    "missing",
    sorted(REQUIRED_WORKBOOK_MEMBERS),
)
def test_missing_required_member_rejected(
    capture,
    missing,
):
    members = [
        (name, content)
        for name, content in _required_members()
        if name != missing
    ]

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="components are missing",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members))
        )


def test_exact_member_limit_accepted(capture):
    members = _required_members()

    evidence = verify_excel_archive(
        capture(_archive_bytes(members)),
        limits=ExcelArchiveLimits(
            max_members=len(members)
        ),
    )

    assert evidence.member_count == len(members)


def test_member_limit_exceeded(capture):
    members = _required_members()

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="archive exceeds the member limit",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members)),
            limits=ExcelArchiveLimits(
                max_members=len(members) - 1
            ),
        )


def test_exact_individual_size_limit_accepted(capture):
    members = _required_members() + [
        ("xl/synthetic.bin", b"A" * 128)
    ]

    evidence = verify_excel_archive(
        capture(_archive_bytes(members)),
        limits=ExcelArchiveLimits(
            max_member_bytes=128
        ),
    )

    assert evidence.member_count == len(members)


def test_individual_size_limit_exceeded(capture):
    members = _required_members() + [
        ("xl/synthetic.bin", b"A" * 129)
    ]

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="individual member limit",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members)),
            limits=ExcelArchiveLimits(
                max_member_bytes=128
            ),
        )


def test_exact_total_size_limit_accepted(capture):
    members = _required_members()

    total = sum(
        len(content)
        for _, content in members
    )

    evidence = verify_excel_archive(
        capture(_archive_bytes(members)),
        limits=ExcelArchiveLimits(
            max_uncompressed_bytes=total
        ),
    )

    assert evidence.uncompressed_bytes == total


def test_total_size_limit_exceeded(capture):
    members = _required_members()

    total = sum(
        len(content)
        for _, content in members
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="total uncompressed limit",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members)),
            limits=ExcelArchiveLimits(
                max_uncompressed_bytes=total - 1
            ),
        )


def test_highly_compressed_content_limit(capture):
    members = _required_members() + [
        ("xl/synthetic.bin", b"A" * 65536)
    ]

    content = _archive_bytes(members)

    assert len(content) < 65536

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="individual member limit",
    ):
        verify_excel_archive(
            capture(content),
            limits=ExcelArchiveLimits(
                max_member_bytes=1024
            ),
        )


def test_multiple_read_chunks(capture):
    members = _required_members() + [
        ("xl/synthetic.bin", b"A" * 150000)
    ]

    evidence = verify_excel_archive(
        capture(_archive_bytes(members))
    )

    assert evidence.uncompressed_bytes == sum(
        len(content)
        for _, content in members
    )


def test_duplicate_member_rejected(capture):
    members = _required_members() + [
        ("xl/workbook.xml", b"<duplicate/>")
    ]

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="duplicate members",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members))
        )


def test_case_colliding_member_rejected(capture):
    members = _required_members() + [
        ("XL/WORKBOOK.XML", b"<duplicate/>")
    ]

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="duplicate members",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members))
        )


@pytest.mark.parametrize(
    "name",
    [
        "../outside.xml",
        "xl/../outside.xml",
        "xl/./outside.xml",
        "/absolute.xml",
        "C:/absolute.xml",
        "xl\\outside.xml",
        "xl//outside.xml",
        "xl/control\nname.xml",
        "xl/control\tname.xml",
        "xl/control\x7fname.xml",
    ],
)
def test_unsafe_member_path_rejected(capture, name):
    members = _required_members() + [
        (name, b"<synthetic/>")
    ]

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="invalid member path",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members))
        )


def test_empty_directory_member_accepted(capture):
    members = _required_members() + [
        ("xl/synthetic/", b"")
    ]

    evidence = verify_excel_archive(
        capture(_archive_bytes(members))
    )

    assert evidence.member_count == len(members)


def test_nonempty_directory_member_rejected(capture):
    members = _required_members() + [
        ("xl/synthetic/", b"unexpected")
    ]

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="invalid directory",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members))
        )


def test_directory_file_collision_rejected(capture):
    members = _required_members() + [
        ("xl/synthetic/", b""),
        ("xl/synthetic", b"data"),
    ]

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="duplicate members",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members))
        )


@pytest.mark.parametrize(
    "file_type",
    [
        stat.S_IFLNK,
        stat.S_IFIFO,
        stat.S_IFCHR,
        stat.S_IFBLK,
    ],
)
def test_unsupported_member_type_rejected(
    capture,
    file_type,
):
    member = ZipInfo("xl/synthetic.bin")
    member.create_system = 3

    member.external_attr = (
        (file_type | 0o600) << 16
    )

    members = _required_members() + [
        (member, b"synthetic")
    ]

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="unsupported member type",
    ):
        verify_excel_archive(
            capture(_archive_bytes(members))
        )


def test_encrypted_member_rejected(capture):
    content = _mark_encrypted(
        _archive_bytes()
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="Encrypted Excel archive members",
    ):
        verify_excel_archive(
            capture(content)
        )


def test_unsupported_compression_rejected(capture):
    content = _archive_bytes(
        compression=ZIP_BZIP2
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="Unsupported Excel archive compression",
    ):
        verify_excel_archive(
            capture(content)
        )


def test_corrupted_member_crc_rejected(capture):
    content = _archive_bytes(
        compression=ZIP_STORED
    )

    corrupted = _corrupt_stored_member(
        content,
        "xl/workbook.xml",
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="archive could not be safely verified",
    ):
        verify_excel_archive(
            capture(corrupted)
        )


def test_truncated_archive_rejected(capture):
    content = _archive_bytes()

    with pytest.raises(ExcelArchiveSafetyError):
        verify_excel_archive(
            capture(content[:-20])
        )


@pytest.mark.parametrize(
    "attribute",
    [
        "max_members",
        "max_member_bytes",
        "max_uncompressed_bytes",
    ],
)
@pytest.mark.parametrize(
    "value",
    [0, -1, True, False, 1.5, "100", None],
)
def test_invalid_archive_limits(attribute, value):
    with pytest.raises(
        ExcelArchiveSafetyError,
        match="Invalid Excel archive resource limit",
    ):
        ExcelArchiveLimits(
            **{attribute: value}
        )


def test_invalid_limits_object_rejected(capture):
    with pytest.raises(
        ExcelArchiveSafetyError,
        match="Invalid Excel archive resource limits",
    ):
        verify_excel_archive(
            capture(_archive_bytes()),
            limits=None,
        )


def test_unverified_content_rejected():
    with pytest.raises(
        ExcelArchiveSafetyError,
        match="Verified file content is required",
    ):
        verify_excel_archive(b"unverified")


def test_non_excel_content_rejected(capture):
    captured = capture(
        b"id,name\n1,Synthetic\n",
        source_type="csv",
    )

    with pytest.raises(
        ExcelArchiveSafetyError,
        match="Excel content is required",
    ):
        verify_excel_archive(captured)


def test_repeated_verification_is_consistent(capture):
    captured = capture(
        _workbook_bytes()
    )

    assert verify_excel_archive(
        captured
    ) == verify_excel_archive(
        captured
    )


def test_source_change_does_not_change_evidence(capture):
    captured = capture(
        _workbook_bytes()
    )

    expected = verify_excel_archive(
        captured
    )

    captured.evidence.resolved_path.write_bytes(
        b"replacement"
    )

    assert verify_excel_archive(
        captured
    ) == expected


def test_source_removal_does_not_prevent_verification(
    capture,
):
    captured = capture(
        _workbook_bytes()
    )

    expected = verify_excel_archive(
        captured
    )

    captured.evidence.resolved_path.unlink()

    assert verify_excel_archive(
        captured
    ) == expected


def test_archive_evidence_is_immutable(capture):
    evidence = verify_excel_archive(
        capture(_archive_bytes())
    )

    with pytest.raises(FrozenInstanceError):
        evidence.member_count = 999


def test_archive_evidence_contains_only_aggregates(
    capture,
):
    members = _required_members() + [
        (
            "xl/SENSITIVE_TEST_NAME.xml",
            b"SENSITIVE_TEST_VALUE",
        )
    ]

    evidence = verify_excel_archive(
        capture(_archive_bytes(members))
    )

    assert set(vars(evidence)) == {
        "member_count",
        "uncompressed_bytes",
    }

    assert "SENSITIVE_TEST_NAME" not in repr(
        evidence
    )

    assert "SENSITIVE_TEST_VALUE" not in repr(
        evidence
    )


def test_archive_errors_are_sanitized(capture):
    members = _required_members() + [
        (
            "../SENSITIVE_TEST_NAME.xml",
            b"SENSITIVE_TEST_VALUE",
        )
    ]

    captured = capture(
        _archive_bytes(members)
    )

    with pytest.raises(
        ExcelArchiveSafetyError
    ) as exc:
        verify_excel_archive(captured)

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

    verify_excel_archive(captured)

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns


def test_verification_does_not_extract_files(capture):
    captured = capture(
        _workbook_bytes()
    )

    root = captured.evidence.resolved_path.parent

    before = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    verify_excel_archive(captured)

    after = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    assert before == after
