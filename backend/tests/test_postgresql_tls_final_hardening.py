"""Final trusted TLS authorization boundary tests."""

import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core.config import settings
from app.services.postgresql_profiling_account_management import (
    PostgreSQLProfilingAccountManagementError,
    _require_current_approval_tls_evidence,
)
from app.services.data_quality_execution_committed_connection_authorization import (
    CommittedConnectionAuthorizationUnavailableError,
    verify_committed_connection_authorization,
)


CA_BYTES = b"synthetic approved CA content"


@pytest.fixture
def trusted_ca(tmp_path, monkeypatch):
    path = tmp_path / "trusted-ca.pem"
    path.write_bytes(CA_BYTES)

    monkeypatch.setattr(
        settings,
        "postgresql_verification_ssl_root_cert",
        str(path),
    )

    return path


def test_current_verified_ca_allows_approval_boundary(trusted_ca):
    identity = SimpleNamespace(
        verified_ca_sha256=hashlib.sha256(CA_BYTES).hexdigest(),
    )

    assert _require_current_approval_tls_evidence(identity) is None


@pytest.mark.parametrize(
    "fingerprint",
    [None, "", "x" * 64, "A" * 64, "0" * 63, True],
)
def test_invalid_verified_ca_blocks_approval_boundary(
    trusted_ca,
    fingerprint,
):
    identity = SimpleNamespace(
        verified_ca_sha256=fingerprint,
    )

    with pytest.raises(
        PostgreSQLProfilingAccountManagementError,
        match="Current PostgreSQL TLS verification is required",
    ):
        _require_current_approval_tls_evidence(identity)


def test_missing_verified_ca_attribute_blocks_approval(trusted_ca):
    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        _require_current_approval_tls_evidence(SimpleNamespace())


def test_rotated_ca_blocks_approval_until_reverified(trusted_ca):
    identity = SimpleNamespace(
        verified_ca_sha256=hashlib.sha256(CA_BYTES).hexdigest(),
    )

    trusted_ca.write_bytes(b"synthetic replacement CA")

    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        _require_current_approval_tls_evidence(identity)


def test_removed_ca_blocks_approval(trusted_ca):
    identity = SimpleNamespace(
        verified_ca_sha256=hashlib.sha256(CA_BYTES).hexdigest(),
    )

    trusted_ca.unlink()

    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        _require_current_approval_tls_evidence(identity)


@pytest.fixture
def historical_evidence():
    evidence = SimpleNamespace(
        execution_id=uuid4(),
        project_id=uuid4(),
        data_source_id=uuid4(),
        connection_revision=4,
        authorized_host="synthetic.example.invalid",
        authorized_port=5432,
        authorized_database="synthetic_database",
        authorized_ip="192.0.2.10",
        authorized_at=datetime.now(timezone.utc),
        authorized_ca_sha256=hashlib.sha256(CA_BYTES).hexdigest(),
    )

    db = Mock()
    db.scalar.return_value = evidence

    return evidence, db


def inspect_evidence(evidence, db):
    return verify_committed_connection_authorization(
        session_factory=lambda: db,
        execution_id=evidence.execution_id,
        project_id=evidence.project_id,
        data_source_id=evidence.data_source_id,
        expected_connection_revision=evidence.connection_revision,
    )


def test_historical_evidence_survives_ca_rotation(
    trusted_ca,
    historical_evidence,
):
    evidence, db = historical_evidence
    original = evidence.authorized_ca_sha256

    trusted_ca.write_bytes(b"synthetic replacement CA")

    assert inspect_evidence(evidence, db) == evidence.execution_id
    assert evidence.authorized_ca_sha256 == original

    db.close.assert_called_once()
    db.commit.assert_not_called()
    db.flush.assert_not_called()
    db.add.assert_not_called()


@pytest.mark.parametrize(
    "fingerprint",
    [None, "", "x" * 64, "A" * 64, "0" * 63, True],
)
def test_invalid_historical_fingerprint_rejected(
    historical_evidence,
    fingerprint,
):
    evidence, db = historical_evidence
    evidence.authorized_ca_sha256 = fingerprint

    with pytest.raises(
        CommittedConnectionAuthorizationUnavailableError,
        match="Persisted TLS authorization evidence",
    ):
        inspect_evidence(evidence, db)

    db.close.assert_called_once()
    db.commit.assert_not_called()


def test_missing_historical_fingerprint_rejected(historical_evidence):
    evidence, db = historical_evidence
    del evidence.authorized_ca_sha256

    with pytest.raises(
        CommittedConnectionAuthorizationUnavailableError,
    ):
        inspect_evidence(evidence, db)

    db.close.assert_called_once()


def test_historical_evidence_does_not_require_current_ca(
    trusted_ca,
    historical_evidence,
):
    evidence, db = historical_evidence
    trusted_ca.unlink()

    assert inspect_evidence(evidence, db) == evidence.execution_id

    db.close.assert_called_once()
    db.commit.assert_not_called()
