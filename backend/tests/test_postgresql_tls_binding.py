"""Offline security contract for PostgreSQL trusted TLS binding.

All certificate material is synthetic. These tests do not perform
network operations or establish PostgreSQL connections.
"""

import hashlib
import os
import stat
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBindingError,
    capture_postgresql_tls_binding,
    materialize_postgresql_tls_binding,
)


SYNTHETIC_CA = b"synthetic CA bytes\r\nsecond line\n"


@pytest.fixture
def context(tmp_path):
    ca = tmp_path / "trusted-ca.pem"
    ca.write_bytes(SYNTHETIC_CA)

    settings = SimpleNamespace(
        postgresql_verification_ssl_root_cert=str(ca),
    )

    return SimpleNamespace(
        ca=ca,
        settings=settings,
        digest=hashlib.sha256(SYNTHETIC_CA).hexdigest(),
    )


def capture(context):
    return capture_postgresql_tls_binding(
        settings=context.settings,
    )


def materialize(context, binding):
    return materialize_postgresql_tls_binding(
        settings=context.settings,
        binding=binding,
    )


def test_capture_exact_certificate_digest(context):
    binding = capture(context)

    assert binding.ca_sha256 == context.digest


def test_capture_records_configured_path(context):
    binding = capture(context)

    assert binding.ca_path == str(context.ca)


def test_binding_is_immutable(context):
    binding = capture(context)

    with pytest.raises(FrozenInstanceError):
        binding.ca_sha256 = "0" * 64


def test_binding_repr_does_not_include_certificate_bytes(context):
    binding = capture(context)

    assert "synthetic CA bytes" not in repr(binding)


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "system", 123, True, b"ca.pem", "ca\x00.pem"],
)
def test_invalid_configured_ca_rejected(context, value):
    context.settings.postgresql_verification_ssl_root_cert = value

    with pytest.raises(PostgreSQLTLSBindingError):
        capture(context)


def test_missing_certificate_rejected(context):
    context.ca.unlink()

    with pytest.raises(PostgreSQLTLSBindingError):
        capture(context)


def test_empty_certificate_rejected(context):
    context.ca.write_bytes(b"")

    with pytest.raises(PostgreSQLTLSBindingError):
        capture(context)


def test_directory_rejected(context):
    context.settings.postgresql_verification_ssl_root_cert = str(
        context.ca.parent
    )

    with pytest.raises(PostgreSQLTLSBindingError):
        capture(context)


def test_oversized_certificate_rejected(context):
    context.ca.write_bytes(b"x" * (4 * 1024 * 1024 + 1))

    with pytest.raises(PostgreSQLTLSBindingError):
        capture(context)


@pytest.mark.skipif(
    not hasattr(os, "mkfifo"),
    reason="FIFO requires POSIX support",
)
def test_fifo_rejected_without_reading(context):
    context.ca.unlink()
    os.mkfifo(context.ca)

    with pytest.raises(PostgreSQLTLSBindingError):
        capture(context)


def test_materialization_uses_exact_bytes(context):
    binding = capture(context)

    with materialize(context, binding) as path:
        copy = Path(path)

        assert copy.is_file()
        assert copy != context.ca
        assert copy.read_bytes() == SYNTHETIC_CA

    assert not copy.exists()
    assert context.ca.read_bytes() == SYNTHETIC_CA


@pytest.mark.skipif(
    os.name != "posix",
    reason="POSIX permission assertion",
)
def test_materialized_file_and_directory_are_private(context):
    binding = capture(context)

    with materialize(context, binding) as path:
        copy = Path(path)

        file_mode = stat.S_IMODE(copy.stat().st_mode)
        directory_mode = stat.S_IMODE(copy.parent.stat().st_mode)

        assert file_mode & 0o077 == 0
        assert directory_mode & 0o077 == 0


def test_cleanup_after_success(context):
    binding = capture(context)

    with materialize(context, binding) as path:
        copy = Path(path)
        parent = copy.parent

        assert copy.exists()

    assert not copy.exists()
    assert not parent.exists()


def test_cleanup_after_consumer_failure(context):
    binding = capture(context)

    with pytest.raises(RuntimeError, match="synthetic failure"):
        with materialize(context, binding) as path:
            copy = Path(path)
            parent = copy.parent

            raise RuntimeError("synthetic failure")

    assert not copy.exists()
    assert not parent.exists()


def test_changed_certificate_contents_rejected(context):
    binding = capture(context)
    context.ca.write_bytes(b"substituted CA")

    with pytest.raises(PostgreSQLTLSBindingError):
        with materialize(context, binding):
            pytest.fail("Changed CA reached consumer")


def test_changed_configured_path_rejected_even_with_same_bytes(context):
    binding = capture(context)

    alternate = context.ca.parent / "alternate.pem"
    alternate.write_bytes(SYNTHETIC_CA)

    context.settings.postgresql_verification_ssl_root_cert = str(
        alternate
    )

    with pytest.raises(PostgreSQLTLSBindingError):
        with materialize(context, binding):
            pytest.fail("Changed CA path reached consumer")


def test_removed_certificate_rejected_during_materialization(context):
    binding = capture(context)
    context.ca.unlink()

    with pytest.raises(PostgreSQLTLSBindingError):
        with materialize(context, binding):
            pytest.fail("Missing CA reached consumer")


@pytest.mark.parametrize(
    "binding",
    [None, {}, "invalid", 123, True],
)
def test_invalid_binding_rejected(context, binding):
    with pytest.raises(PostgreSQLTLSBindingError):
        with materialize(context, binding):
            pytest.fail("Invalid binding reached consumer")


@pytest.mark.parametrize(
    "digest",
    [None, "", "0" * 63, "z" * 64, "0" * 64, 123],
)
def test_invalid_or_mismatched_digest_rejected(context, digest):
    with pytest.raises(PostgreSQLTLSBindingError):
        binding = replace(capture(context), ca_sha256=digest)

        with materialize(context, binding):
            pytest.fail("Invalid digest reached consumer")


def test_original_file_replacement_does_not_change_private_copy(context):
    binding = capture(context)

    with materialize(context, binding) as path:
        copy = Path(path)

        context.ca.write_bytes(b"replacement certificate")

        assert copy.read_bytes() == SYNTHETIC_CA
        assert hashlib.sha256(copy.read_bytes()).hexdigest() == (
            context.digest
        )

    assert not copy.exists()


def test_repeated_materialization_uses_separate_private_paths(context):
    binding = capture(context)

    with materialize(context, binding) as first:
        with materialize(context, binding) as second:
            assert first != second
            assert Path(first).read_bytes() == SYNTHETIC_CA
            assert Path(second).read_bytes() == SYNTHETIC_CA


def test_errors_do_not_expose_certificate_contents(context):
    binding = capture(context)
    context.ca.write_bytes(b"synthetic-sensitive-marker")

    with pytest.raises(PostgreSQLTLSBindingError) as exc:
        with materialize(context, binding):
            pytest.fail("Changed CA reached consumer")

    assert "synthetic-sensitive-marker" not in str(exc.value)
    assert "synthetic-sensitive-marker" not in repr(exc.value)


def test_missing_ca_error_does_not_expose_configured_path(context):
    context.ca.unlink()

    with pytest.raises(PostgreSQLTLSBindingError) as exc:
        capture(context)

    assert str(context.ca) not in str(exc.value)
