"""Trusted PostgreSQL TLS revalidation security contracts.

All connection identities, CA contents, database sessions, and
destination policy results are synthetic.

These tests do not contact source databases or perform real DNS
resolution.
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
from app.services import postgresql_execution_authorization as execution
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBindingError,
)


CA_BYTES = b"synthetic revalidation CA bundle\n"
CA_SHA256 = hashlib.sha256(CA_BYTES).hexdigest()

REPLACEMENT_CA_BYTES = b"synthetic replacement CA bundle\n"
REPLACEMENT_CA_SHA256 = hashlib.sha256(
    REPLACEMENT_CA_BYTES
).hexdigest()


AUTHORIZATION_ERRORS = (
    execution.PostgreSQLExecutionAuthorizationError,
    profiling.PostgreSQLProfilingConnectionAuthorizationError,
    PostgreSQLTLSBindingError,
    policy.PostgreSQLVerificationPolicyError,
)


@pytest.fixture
def revalidation_context(tmp_path, monkeypatch):
    ca_path = tmp_path / "trusted-ca.pem"
    ca_path.write_bytes(CA_BYTES)

    monkeypatch.setattr(
        settings,
        "postgresql_verification_ssl_root_cert",
        str(ca_path),
    )

    replacements = {
        "require_postgresql_verification_configuration": (
            lambda *args, **kwargs: None
        ),
        "require_approved_postgresql_destination": (
            lambda *args, **kwargs: None
        ),
        "resolve_approved_postgresql_ip": (
            lambda *args, **kwargs: "192.0.2.10"
        ),
    }

    for name, replacement in replacements.items():
        monkeypatch.setattr(
            policy,
            name,
            replacement,
        )

        for module in (execution, profiling):
            if hasattr(module, name):
                monkeypatch.setattr(
                    module,
                    name,
                    replacement,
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

    query = Mock()
    query.filter.return_value = query
    query.filter_by.return_value = query
    query.execution_options.return_value = query
    query.with_for_update.return_value = query
    query.one_or_none.return_value = identity

    db.query.return_value = query

    dq_snapshot = (
        execution.authorize_postgresql_execution_connection(
            db,
            data_source_id=source_id,
            username="synthetic_reader",
        )
    )

    profiling_snapshot = (
        profiling.authorize_postgresql_profiling_connection(
            db=db,
            data_source_id=source_id,
            username="synthetic_reader",
        )
    )

    db.reset_mock()
    query.reset_mock()

    return SimpleNamespace(
        db=db,
        query=query,
        identity=identity,
        source_id=source_id,
        ca_path=ca_path,
        dq_snapshot=dq_snapshot,
        profiling_snapshot=profiling_snapshot,
    )


def revalidate(context, workload):
    if workload == "profiling":
        return profiling.revalidate_postgresql_profiling_connection(
            db=context.db,
            data_source_id=context.source_id,
            snapshot=context.profiling_snapshot,
        )

    snapshot = context.dq_snapshot

    arguments = {
        "data_source_id": context.source_id,
        "expected_host": snapshot.host,
        "expected_port": snapshot.port,
        "expected_database": snapshot.database,
        "expected_revision": snapshot.connection_revision,
    }

    # The current implementation has no TLS binding.
    # Once the snapshot carries one, revalidation must consume it.
    if hasattr(snapshot, "tls_binding"):
        arguments["expected_tls_binding"] = snapshot.tls_binding

    return execution.revalidate_postgresql_execution_connection(
        context.db,
        **arguments,
    )


def assert_no_transaction_writes(context):
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.add.assert_not_called()
    context.db.delete.assert_not_called()


@pytest.mark.parametrize("workload", ["dq", "profiling"])
def test_revalidation_accepts_unchanged_tls_evidence(
    revalidation_context,
    workload,
):
    context = revalidation_context

    revalidate(context, workload)

    context.query.with_for_update.assert_called_once()

    assert_no_transaction_writes(context)


@pytest.mark.parametrize("workload", ["dq", "profiling"])
def test_revalidation_rejects_changed_ca_contents(
    revalidation_context,
    workload,
):
    context = revalidation_context

    context.ca_path.write_bytes(
        REPLACEMENT_CA_BYTES
    )

    with pytest.raises(AUTHORIZATION_ERRORS):
        revalidate(context, workload)

    assert_no_transaction_writes(context)


@pytest.mark.parametrize("workload", ["dq", "profiling"])
@pytest.mark.parametrize(
    "stored_fingerprint",
    [
        None,
        "",
        "z" * 64,
        REPLACEMENT_CA_SHA256,
    ],
    ids=[
        "missing",
        "empty",
        "malformed",
        "changed",
    ],
)
def test_revalidation_rejects_changed_verified_evidence(
    revalidation_context,
    workload,
    stored_fingerprint,
):
    context = revalidation_context

    context.identity.verified_ca_sha256 = (
        stored_fingerprint
    )

    with pytest.raises(AUTHORIZATION_ERRORS):
        revalidate(context, workload)

    assert_no_transaction_writes(context)


@pytest.mark.parametrize("workload", ["dq", "profiling"])
def test_revalidation_rejects_replaced_trust_even_when_current_evidence_matches(
    revalidation_context,
    workload,
):
    context = revalidation_context

    context.ca_path.write_bytes(
        REPLACEMENT_CA_BYTES
    )

    context.identity.verified_ca_sha256 = (
        REPLACEMENT_CA_SHA256
    )

    # The current CA and stored fingerprint now agree,
    # but the earlier authorization snapshot is stale.
    # The unchanged revision is deliberately simulated.
    with pytest.raises(AUTHORIZATION_ERRORS):
        revalidate(context, workload)

    assert_no_transaction_writes(context)


@pytest.mark.parametrize("workload", ["dq", "profiling"])
def test_revalidation_rejects_revoked_verification(
    revalidation_context,
    workload,
):
    context = revalidation_context

    context.identity.is_verified = False

    with pytest.raises(AUTHORIZATION_ERRORS):
        revalidate(context, workload)

    assert_no_transaction_writes(context)
