"""Focused security tests for PostgreSQL TLS evidence validation.

All certificate contents and paths are synthetic.
No database connections or real certificates are required.
"""

from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest

from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBinding,
    PostgreSQLTLSBindingError,
    capture_postgresql_tls_binding,
)
from app.services.postgresql_tls_evidence import (
    capture_verified_postgresql_tls_binding,
    revalidate_postgresql_tls_evidence,
    revalidate_postgresql_tls_snapshot,
)


CA_BYTES = b"synthetic trusted CA evidence\n"
REPLACEMENT_BYTES = b"synthetic replacement CA evidence\n"

CA_SHA256 = sha256(CA_BYTES).hexdigest()
REPLACEMENT_SHA256 = sha256(
    REPLACEMENT_BYTES
).hexdigest()

INVALID_FINGERPRINTS = [
    None,
    "",
    " ",
    "0" * 63,
    "0" * 65,
    "z" * 64,
    "A" * 64,
    "0" * 64 + "\n",
    123,
    True,
    b"0" * 64,
]


@pytest.fixture
def context(tmp_path):
    certificate = tmp_path / "synthetic-ca.pem"
    certificate.write_bytes(CA_BYTES)

    settings = SimpleNamespace(
        postgresql_verification_ssl_root_cert=str(certificate)
    )

    binding = capture_postgresql_tls_binding(
        settings=settings,
    )

    return SimpleNamespace(
        certificate=certificate,
        settings=settings,
        binding=binding,
    )


def test_capture_matching_verified_evidence(context):
    result = capture_verified_postgresql_tls_binding(
        settings=context.settings,
        verified_ca_sha256=CA_SHA256,
    )

    assert isinstance(result, PostgreSQLTLSBinding)
    assert result == context.binding
    assert result.ca_sha256 == CA_SHA256
    assert result.ca_path == str(context.certificate)


@pytest.mark.parametrize(
    "fingerprint",
    INVALID_FINGERPRINTS,
)
def test_capture_rejects_invalid_verified_evidence(
    context,
    fingerprint,
):
    with pytest.raises(PostgreSQLTLSBindingError):
        capture_verified_postgresql_tls_binding(
            settings=context.settings,
            verified_ca_sha256=fingerprint,
        )


def test_capture_rejects_mismatched_verified_evidence(
    context,
):
    with pytest.raises(PostgreSQLTLSBindingError):
        capture_verified_postgresql_tls_binding(
            settings=context.settings,
            verified_ca_sha256=REPLACEMENT_SHA256,
        )


def test_capture_rejects_changed_certificate(context):
    context.certificate.write_bytes(REPLACEMENT_BYTES)

    with pytest.raises(PostgreSQLTLSBindingError):
        capture_verified_postgresql_tls_binding(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
        )


def test_capture_rejects_removed_certificate(context):
    context.certificate.unlink()

    with pytest.raises(PostgreSQLTLSBindingError):
        capture_verified_postgresql_tls_binding(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
        )


def test_snapshot_accepts_unchanged_trust(context):
    result = revalidate_postgresql_tls_snapshot(
        settings=context.settings,
        verified_ca_sha256=CA_SHA256,
        expected_tls_binding=context.binding,
    )

    assert result == context.binding


@pytest.mark.parametrize(
    "invalid_binding",
    [None, {}, "invalid", 123, True],
)
def test_snapshot_rejects_invalid_binding_type(
    context,
    invalid_binding,
):
    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_snapshot(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            expected_tls_binding=invalid_binding,
        )


@pytest.mark.parametrize(
    "invalid_path",
    [None, "", " ", "system", " SYSTEM ", "ca\x00.pem", 123],
)
def test_snapshot_rejects_invalid_original_path(
    context,
    invalid_path,
):
    binding = replace(
        context.binding,
        ca_path=invalid_path,
    )

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_snapshot(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            expected_tls_binding=binding,
        )


@pytest.mark.parametrize(
    "fingerprint",
    INVALID_FINGERPRINTS,
)
def test_snapshot_rejects_invalid_original_fingerprint(
    context,
    fingerprint,
):
    binding = replace(
        context.binding,
        ca_sha256=fingerprint,
    )

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_snapshot(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            expected_tls_binding=binding,
        )


@pytest.mark.parametrize(
    "fingerprint",
    INVALID_FINGERPRINTS,
)
def test_snapshot_rejects_invalid_verified_fingerprint(
    context,
    fingerprint,
):
    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_snapshot(
            settings=context.settings,
            verified_ca_sha256=fingerprint,
            expected_tls_binding=context.binding,
        )


def test_snapshot_rejects_changed_certificate(context):
    context.certificate.write_bytes(REPLACEMENT_BYTES)

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_snapshot(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            expected_tls_binding=context.binding,
        )


def test_snapshot_rejects_changed_path_with_same_bytes(
    context,
    tmp_path,
):
    replacement = tmp_path / "replacement-ca.pem"
    replacement.write_bytes(CA_BYTES)

    context.settings.postgresql_verification_ssl_root_cert = (
        str(replacement)
    )

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_snapshot(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            expected_tls_binding=context.binding,
        )


def test_snapshot_rejects_replaced_trust_and_evidence(
    context,
):
    context.certificate.write_bytes(REPLACEMENT_BYTES)

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_snapshot(
            settings=context.settings,
            verified_ca_sha256=REPLACEMENT_SHA256,
            expected_tls_binding=context.binding,
        )


def test_snapshot_rejects_removed_certificate(context):
    context.certificate.unlink()

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_snapshot(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            expected_tls_binding=context.binding,
        )


def test_persisted_evidence_accepts_matching_trust(
    context,
):
    result = revalidate_postgresql_tls_evidence(
        settings=context.settings,
        verified_ca_sha256=CA_SHA256,
        authorized_ca_sha256=CA_SHA256,
    )

    assert result == context.binding


@pytest.mark.parametrize(
    "fingerprint",
    INVALID_FINGERPRINTS,
)
def test_persisted_evidence_rejects_invalid_authorization(
    context,
    fingerprint,
):
    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_evidence(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            authorized_ca_sha256=fingerprint,
        )


@pytest.mark.parametrize(
    "fingerprint",
    INVALID_FINGERPRINTS,
)
def test_persisted_evidence_rejects_invalid_verification(
    context,
    fingerprint,
):
    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_evidence(
            settings=context.settings,
            verified_ca_sha256=fingerprint,
            authorized_ca_sha256=CA_SHA256,
        )


def test_persisted_evidence_rejects_conflicting_fingerprints(
    context,
):
    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_evidence(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            authorized_ca_sha256=REPLACEMENT_SHA256,
        )


def test_persisted_evidence_rejects_changed_certificate(
    context,
):
    context.certificate.write_bytes(REPLACEMENT_BYTES)

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_evidence(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            authorized_ca_sha256=CA_SHA256,
        )


def test_persisted_evidence_rejects_replaced_verification(
    context,
):
    context.certificate.write_bytes(REPLACEMENT_BYTES)

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_evidence(
            settings=context.settings,
            verified_ca_sha256=REPLACEMENT_SHA256,
            authorized_ca_sha256=CA_SHA256,
        )


def test_persisted_evidence_rejects_removed_certificate(
    context,
):
    context.certificate.unlink()

    with pytest.raises(PostgreSQLTLSBindingError):
        revalidate_postgresql_tls_evidence(
            settings=context.settings,
            verified_ca_sha256=CA_SHA256,
            authorized_ca_sha256=CA_SHA256,
        )


def test_persisted_evidence_accepts_same_bytes_at_new_path(
    context,
    tmp_path,
):
    """Persisted evidence binds bytes, not historical paths."""

    replacement = tmp_path / "replacement-ca.pem"
    replacement.write_bytes(CA_BYTES)

    context.settings.postgresql_verification_ssl_root_cert = (
        str(replacement)
    )

    result = revalidate_postgresql_tls_evidence(
        settings=context.settings,
        verified_ca_sha256=CA_SHA256,
        authorized_ca_sha256=CA_SHA256,
    )

    assert result.ca_path == str(replacement)
    assert result.ca_sha256 == CA_SHA256
    assert result != context.binding


@pytest.mark.parametrize(
    "operation",
    ["capture", "snapshot", "persisted"],
)
def test_evidence_errors_do_not_expose_sensitive_values(
    context,
    operation,
):
    context.certificate.write_bytes(REPLACEMENT_BYTES)

    with pytest.raises(PostgreSQLTLSBindingError) as caught:
        if operation == "capture":
            capture_verified_postgresql_tls_binding(
                settings=context.settings,
                verified_ca_sha256=CA_SHA256,
            )
        elif operation == "snapshot":
            revalidate_postgresql_tls_snapshot(
                settings=context.settings,
                verified_ca_sha256=CA_SHA256,
                expected_tls_binding=context.binding,
            )
        else:
            revalidate_postgresql_tls_evidence(
                settings=context.settings,
                verified_ca_sha256=CA_SHA256,
                authorized_ca_sha256=CA_SHA256,
            )

    message = str(caught.value)

    assert str(context.certificate) not in message
    assert CA_BYTES.decode().strip() not in message
    assert REPLACEMENT_BYTES.decode().strip() not in message
    assert CA_SHA256 not in message
    assert REPLACEMENT_SHA256 not in message


def test_evidence_validation_preserves_original_certificate(
    context,
):
    original = context.certificate.stat()

    capture_verified_postgresql_tls_binding(
        settings=context.settings,
        verified_ca_sha256=CA_SHA256,
    )

    revalidate_postgresql_tls_snapshot(
        settings=context.settings,
        verified_ca_sha256=CA_SHA256,
        expected_tls_binding=context.binding,
    )

    revalidate_postgresql_tls_evidence(
        settings=context.settings,
        verified_ca_sha256=CA_SHA256,
        authorized_ca_sha256=CA_SHA256,
    )

    assert context.certificate.read_bytes() == CA_BYTES

    current = context.certificate.stat()

    assert current.st_size == original.st_size
    assert current.st_mtime_ns == original.st_mtime_ns
    assert current.st_mode == original.st_mode
