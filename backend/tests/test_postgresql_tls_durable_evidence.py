"""Durable PostgreSQL TLS authorization evidence contracts.

All identities, ownership records, CA contents, and database
sessions are synthetic. No source database access is performed.
"""

import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core.config import settings
from app.models.data_quality_workload_ownership import (
    DataQualityWorkloadOwnership,
)
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.services import postgresql_verification_policy as policy
from app.services import postgresql_execution_authorization as execution
from app.services.data_quality_execution_connection_authorization import (
    stage_execution_connection_authorization,
)
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBindingError,
)


CA_BYTES = b"synthetic durable authorization CA bundle\n"
CA_SHA256 = hashlib.sha256(CA_BYTES).hexdigest()

REPLACEMENT_CA_BYTES = b"synthetic replacement CA bundle\n"
REPLACEMENT_CA_SHA256 = hashlib.sha256(
    REPLACEMENT_CA_BYTES
).hexdigest()


AUTHORIZATION_ERRORS = (
    execution.PostgreSQLExecutionAuthorizationError,
    PostgreSQLTLSBindingError,
    policy.PostgreSQLVerificationPolicyError,
)


def make_locked_query(record):
    query = Mock()

    query.filter.return_value = query
    query.filter_by.return_value = query
    query.execution_options.return_value = query
    query.with_for_update.return_value = query
    query.one_or_none.return_value = record

    return query


@pytest.fixture
def evidence_context(tmp_path, monkeypatch):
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

        if hasattr(execution, name):
            monkeypatch.setattr(
                execution,
                name,
                replacement,
            )

    source_id = uuid4()
    project_id = uuid4()
    execution_id = uuid4()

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

    ownership = SimpleNamespace(
        execution_id=execution_id,
        project_id=project_id,
        data_source_id=source_id,
        ownership_state="reserved",
        released_at=None,
        release_actor=None,
        release_reason=None,
        release_evidence_reference=None,
    )

    ownership_query = make_locked_query(ownership)
    identity_query = make_locked_query(identity)

    db = Mock()
    db.get.return_value = identity

    def select_query(model):
        if model is DataQualityWorkloadOwnership:
            return ownership_query

        if model is PostgreSQLConnectionIdentity:
            return identity_query

        raise AssertionError(
            "Unexpected metadata model requested."
        )

    db.query.side_effect = select_query

    snapshot = (
        execution.authorize_postgresql_execution_connection(
            db,
            data_source_id=source_id,
            username="synthetic_reader",
        )
    )

    db.reset_mock()
    ownership_query.reset_mock()
    identity_query.reset_mock()

    return SimpleNamespace(
        db=db,
        identity=identity,
        ownership=ownership,
        ownership_query=ownership_query,
        identity_query=identity_query,
        source_id=source_id,
        project_id=project_id,
        execution_id=execution_id,
        snapshot=snapshot,
        ca_path=ca_path,
    )


def stage(context):
    return stage_execution_connection_authorization(
        context.db,
        execution_id=context.execution_id,
        project_id=context.project_id,
        data_source_id=context.source_id,
        snapshot=context.snapshot,
    )


def assert_no_evidence_staged(context):
    context.db.add.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()


def test_staged_authorization_persists_bound_ca_fingerprint(
    evidence_context,
):
    context = evidence_context

    stage(context)

    context.db.add.assert_called_once()
    context.db.flush.assert_called_once()

    evidence = context.db.add.call_args.args[0]

    assert evidence.authorized_ca_sha256 == CA_SHA256

    assert evidence.execution_id == context.execution_id
    assert evidence.project_id == context.project_id
    assert evidence.data_source_id == context.source_id
    assert evidence.connection_revision == 4

    assert evidence.authorized_host == context.identity.host
    assert evidence.authorized_port == 5432
    assert evidence.authorized_database == "synthetic_database"
    assert evidence.authorized_ip == "192.0.2.10"

    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()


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
        "different",
    ],
)
def test_staging_rejects_invalid_verified_tls_evidence(
    evidence_context,
    stored_fingerprint,
):
    context = evidence_context

    context.identity.verified_ca_sha256 = (
        stored_fingerprint
    )

    with pytest.raises(AUTHORIZATION_ERRORS):
        stage(context)

    assert_no_evidence_staged(context)


def test_staging_rejects_changed_ca_contents(
    evidence_context,
):
    context = evidence_context

    context.ca_path.write_bytes(
        REPLACEMENT_CA_BYTES
    )

    with pytest.raises(AUTHORIZATION_ERRORS):
        stage(context)

    assert_no_evidence_staged(context)


def test_staging_rejects_stale_snapshot_after_trust_replacement(
    evidence_context,
):
    context = evidence_context

    context.ca_path.write_bytes(
        REPLACEMENT_CA_BYTES
    )

    context.identity.verified_ca_sha256 = (
        REPLACEMENT_CA_SHA256
    )

    # Simulate replacement without a revision increment.
    # The original authorization must still be rejected.
    with pytest.raises(AUTHORIZATION_ERRORS):
        stage(context)

    assert_no_evidence_staged(context)


def test_staging_retains_original_fingerprint_evidence(
    evidence_context,
):
    context = evidence_context

    stage(context)

    evidence = context.db.add.call_args.args[0]

    context.ca_path.write_bytes(
        REPLACEMENT_CA_BYTES
    )

    context.identity.verified_ca_sha256 = (
        REPLACEMENT_CA_SHA256
    )

    assert evidence.authorized_ca_sha256 == CA_SHA256

    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()


def test_staging_preserves_transaction_ownership(
    evidence_context,
):
    context = evidence_context

    stage(context)

    context.ownership_query.with_for_update.assert_called_once()
    context.identity_query.with_for_update.assert_called_once()

    context.db.add.assert_called_once()
    context.db.flush.assert_called_once()

    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()
    context.db.delete.assert_not_called()


def test_staging_rejects_revoked_verification(
    evidence_context,
):
    context = evidence_context

    context.identity.is_verified = False

    with pytest.raises(AUTHORIZATION_ERRORS):
        stage(context)

    assert_no_evidence_staged(context)


def test_staging_rejects_changed_connection_revision(
    evidence_context,
):
    context = evidence_context

    context.identity.connection_revision = 5

    with pytest.raises(AUTHORIZATION_ERRORS):
        stage(context)

    assert_no_evidence_staged(context)


def test_staging_preserves_reserved_ownership_requirement(
    evidence_context,
):
    context = evidence_context

    context.ownership.ownership_state = "released"

    with pytest.raises(
        ValueError,
        match="not reserved",
    ):
        stage(context)

    assert_no_evidence_staged(context)
