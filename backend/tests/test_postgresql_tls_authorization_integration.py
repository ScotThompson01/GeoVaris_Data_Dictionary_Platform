"""Behavioral contracts for trusted PostgreSQL TLS authorization.

All identities, CA bytes, usernames, and destinations are synthetic.
No source database connections or real DNS requests are performed.
"""

import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core.config import settings
from app.services import postgresql_verification_policy as policy
from app.services import postgresql_profiling_connection_authorization as profiling
from app.services.postgresql_execution_authorization import (
    PostgreSQLExecutionAuthorizationError,
    authorize_postgresql_execution_connection,
)
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBinding,
    PostgreSQLTLSBindingError,
)


CA_BYTES = b"synthetic trusted CA bundle\n"
CA_SHA256 = hashlib.sha256(CA_BYTES).hexdigest()


@pytest.fixture
def authorization_context(tmp_path, monkeypatch):
    ca_path = tmp_path / "trusted-ca.pem"
    ca_path.write_bytes(CA_BYTES)

    monkeypatch.setattr(
        settings,
        "postgresql_verification_ssl_root_cert",
        str(ca_path),
    )

    monkeypatch.setattr(
        policy,
        "require_postgresql_verification_configuration",
        lambda *args, **kwargs: None,
    )

    monkeypatch.setattr(
        policy,
        "require_approved_postgresql_destination",
        lambda *args, **kwargs: None,
    )

    monkeypatch.setattr(
        policy,
        "resolve_approved_postgresql_ip",
        lambda *args, **kwargs: "192.0.2.10",
    )

    monkeypatch.setattr(
        profiling,
        "require_postgresql_profiling_execution_enabled",
        lambda *args, **kwargs: None,
    )

    source_id = uuid4()

    identity = SimpleNamespace(
        data_source_id=source_id,
        host="synthetic.example.invalid",
        port=5432,
        database_name="synthetic_database",
        connection_revision=4,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_ca_sha256=CA_SHA256,
    )

    db = Mock()
    db.get.return_value = identity

    return SimpleNamespace(
        db=db,
        source_id=source_id,
        identity=identity,
        ca_path=ca_path,
    )


def authorize(context, workload):
    arguments = {
        "data_source_id": context.source_id,
        "username": "synthetic_reader",
    }

    if workload == "dq":
        return authorize_postgresql_execution_connection(
            context.db,
            **arguments,
        )

    return profiling.authorize_postgresql_profiling_connection(
        db=context.db,
        **arguments,
    )


AUTHORIZATION_ERRORS = (
    PostgreSQLExecutionAuthorizationError,
    profiling.PostgreSQLProfilingConnectionAuthorizationError,
    PostgreSQLTLSBindingError,
    policy.PostgreSQLVerificationPolicyError,
)


@pytest.mark.parametrize("workload", ["dq", "profiling"])
@pytest.mark.parametrize(
    "stored_fingerprint",
    [
        None,
        "",
        "0" * 63,
        "z" * 64,
        "0" * 64,
    ],
    ids=[
        "legacy-missing",
        "empty",
        "invalid-length",
        "invalid-hex",
        "different-fingerprint",
    ],
)
def test_authorization_rejects_invalid_tls_evidence(
    authorization_context,
    workload,
    stored_fingerprint,
):
    context = authorization_context
    context.identity.verified_ca_sha256 = stored_fingerprint

    with pytest.raises(AUTHORIZATION_ERRORS):
        authorize(context, workload)

    context.db.commit.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.add.assert_not_called()


@pytest.mark.parametrize("workload", ["dq", "profiling"])
def test_authorization_rejects_changed_ca_bytes(
    authorization_context,
    workload,
):
    context = authorization_context

    context.ca_path.write_bytes(
        b"synthetic replacement CA bundle\n"
    )

    with pytest.raises(AUTHORIZATION_ERRORS):
        authorize(context, workload)

    context.db.commit.assert_not_called()
    context.db.flush.assert_not_called()


@pytest.mark.parametrize("workload", ["dq", "profiling"])
def test_authorization_returns_verified_tls_binding(
    authorization_context,
    workload,
):
    context = authorization_context

    snapshot = authorize(context, workload)

    assert isinstance(
        snapshot.tls_binding,
        PostgreSQLTLSBinding,
    )

    assert snapshot.tls_binding.ca_path == str(
        context.ca_path
    )

    assert snapshot.tls_binding.ca_sha256 == CA_SHA256

    assert snapshot.connection_revision == 4
    assert snapshot.config.ssl_mode == "verify-full"
    assert snapshot.config.host_address == "192.0.2.10"
    assert snapshot.config.host == context.identity.host

    context.db.commit.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.add.assert_not_called()


@pytest.mark.parametrize("workload", ["dq", "profiling"])
def test_tls_binding_does_not_override_revoked_verification(
    authorization_context,
    workload,
):
    context = authorization_context
    context.identity.is_verified = False

    with pytest.raises(AUTHORIZATION_ERRORS):
        authorize(context, workload)

    context.db.commit.assert_not_called()
    context.db.flush.assert_not_called()
