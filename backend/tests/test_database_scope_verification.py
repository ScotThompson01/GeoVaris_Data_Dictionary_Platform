"""Offline database scope foundation tests."""

from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest

import app.db.base
from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.services.database_scope_verification import (
    DatabaseScopeVerificationError,
    DatabaseSessionScopeEvidence,
    RegisteredDatabaseScope,
    build_database_scope,
    build_postgresql_registered_scope,
)


@pytest.fixture(params=["postgresql", "sql_server"])
def context(request):
    engine = request.param

    registration = RegisteredDatabaseScope(
        project_id=uuid4(),
        data_source_id=uuid4(),
        source_type=engine,
        connection_revision=1,
        host="synthetic.example",
        port=5432 if engine == "postgresql" else 1433,
        database_name="synthetic_database",
        trust_fingerprint="a" * 64,
    )

    evidence = DatabaseSessionScopeEvidence(
        source_type=engine,
        host=registration.host,
        port=registration.port,
        database_name=registration.database_name,
        principal="synthetic_reader",
        server_identity="synthetic_server",
        database_identity="synthetic_database_identity",
        server_ip="192.0.2.10",
        approved_ip="192.0.2.10",
        trust_fingerprint=registration.trust_fingerprint,
        visibility_policy_id="approved_metadata_scope",
        visibility_policy_revision=1,
        connection_revision=1,
        data_source_id=registration.data_source_id,
    )

    return registration, evidence


def test_stable_identity(context):
    registration, evidence = context

    first = build_database_scope(registration, evidence)
    second = build_database_scope(registration, evidence)

    assert first == second
    assert first.scope_id.startswith("database:v1:")
    assert len(first.scope_id) == 76


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("principal", "different_reader"),
        ("server_identity", "different_server"),
        ("database_identity", "different_database"),
        ("visibility_policy_id", "different_scope"),
        ("visibility_policy_revision", 2),
    ],
)
def test_scope_changes(context, attribute, value):
    registration, evidence = context

    first = build_database_scope(registration, evidence)

    second = build_database_scope(
        registration,
        replace(evidence, **{attribute: value}),
    )

    assert first.scope_id != second.scope_id


def test_connection_revision_changes_scope(context):
    registration, evidence = context

    first = build_database_scope(registration, evidence)

    second = build_database_scope(
        replace(registration, connection_revision=2),
        replace(evidence, connection_revision=2),
    )

    assert first.scope_id != second.scope_id


def test_project_changes_scope(context):
    registration, evidence = context

    first = build_database_scope(registration, evidence)

    second = build_database_scope(
        replace(registration, project_id=uuid4()),
        evidence,
    )

    assert first.scope_id != second.scope_id


def test_approved_ip_change_preserves_logical_scope(context):
    registration, evidence = context

    first = build_database_scope(registration, evidence)

    second = build_database_scope(
        registration,
        replace(
            evidence,
            server_ip="192.0.2.11",
            approved_ip="192.0.2.11",
        ),
    )

    assert first.scope_id == second.scope_id


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("source_type", "unknown"),
        ("host", "other.example"),
        ("port", 9999),
        ("port", True),
        ("database_name", "other_database"),
        ("trust_fingerprint", "b" * 64),
        ("server_ip", "192.0.2.99"),
        ("server_ip", "invalid"),
        ("approved_ip", None),
        ("principal", ""),
        ("principal", "bad\nprincipal"),
        ("server_identity", ""),
        ("database_identity", ""),
        ("visibility_policy_id", ""),
        ("visibility_policy_revision", 0),
        ("visibility_policy_revision", True),
        ("connection_revision", 2),
        ("connection_revision", True),
        ("data_source_id", None),
    ],
)
def test_mismatched_or_invalid_evidence(
    context, attribute, value
):
    registration, evidence = context

    with pytest.raises(DatabaseScopeVerificationError):
        build_database_scope(
            registration,
            replace(evidence, **{attribute: value}),
        )


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("project_id", None),
        ("data_source_id", "invalid"),
        ("connection_revision", 0),
        ("connection_revision", True),
        ("source_type", "csv"),
        ("host", ""),
        ("port", 65536),
        ("database_name", ""),
        ("trust_fingerprint", None),
    ],
)
def test_invalid_registration(context, attribute, value):
    registration, evidence = context

    with pytest.raises(DatabaseScopeVerificationError):
        build_database_scope(
            replace(registration, **{attribute: value}),
            evidence,
        )


def test_cross_source_rejected(context):
    registration, evidence = context

    with pytest.raises(DatabaseScopeVerificationError):
        build_database_scope(
            registration,
            replace(evidence, data_source_id=uuid4()),
        )


def test_missing_evidence_rejected(context):
    registration, _ = context

    with pytest.raises(DatabaseScopeVerificationError):
        build_database_scope(registration, None)


def test_missing_registration_rejected(context):
    _, evidence = context

    with pytest.raises(DatabaseScopeVerificationError):
        build_database_scope(None, evidence)


def test_sensitive_metadata_not_in_result(context):
    registration, evidence = context

    result = build_database_scope(registration, evidence)

    for value in (
        registration.host,
        registration.database_name,
        evidence.principal,
        evidence.server_ip,
        evidence.trust_fingerprint,
    ):
        assert value not in repr(result)


def test_sanitized_failure(context):
    registration, evidence = context

    with pytest.raises(DatabaseScopeVerificationError) as exc:
        build_database_scope(
            registration,
            replace(
                evidence,
                host="SYNTHETIC_PRIVATE_HOST",
            ),
        )

    assert str(exc.value) == (
        "Trusted database scope could not be established."
    )
    assert exc.value.__suppress_context__ is True


@pytest.fixture
def pg_registration():
    source = DataSource(
        id=uuid4(),
        project_id=uuid4(),
        name="Synthetic PostgreSQL",
        source_type="postgresql",
        connection_mode="database",
        is_active=True,
    )

    identity = PostgreSQLConnectionIdentity(
        data_source_id=source.id,
        host="synthetic.example",
        port=5432,
        database_name="synthetic_database",
        connection_revision=1,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_ca_sha256="a" * 64,
    )

    return source, identity


def test_postgresql_registration_adapter(pg_registration):
    source, identity = pg_registration

    result = build_postgresql_registered_scope(
        source, identity
    )

    assert result.project_id == source.project_id
    assert result.data_source_id == source.id
    assert result.connection_revision == 1
    assert result.trust_fingerprint == "a" * 64


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("is_verified", False),
        ("verified_at", None),
        ("verified_at", datetime(2026, 1, 1)),
        ("verified_ca_sha256", None),
        ("connection_revision", 0),
        ("connection_revision", True),
        ("host", ""),
        ("port", 0),
        ("database_name", ""),
        ("data_source_id", None),
    ],
)
def test_invalid_postgresql_identity(
    pg_registration, attribute, value
):
    source, identity = pg_registration

    setattr(identity, attribute, value)

    with pytest.raises(DatabaseScopeVerificationError):
        build_postgresql_registered_scope(source, identity)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("source_type", "sql_server"),
        ("connection_mode", "file"),
        ("is_active", False),
        ("project_id", None),
        ("id", None),
    ],
)
def test_invalid_postgresql_source(
    pg_registration, attribute, value
):
    source, identity = pg_registration

    setattr(source, attribute, value)

    with pytest.raises(DatabaseScopeVerificationError):
        build_postgresql_registered_scope(source, identity)


def test_unregistered_postgresql_rejected(pg_registration):
    source, _ = pg_registration

    with pytest.raises(DatabaseScopeVerificationError):
        build_postgresql_registered_scope(source, None)


def test_sqlserver_cannot_use_postgresql_adapter(
    pg_registration
):
    source, identity = pg_registration
    source.source_type = "sql_server"

    with pytest.raises(DatabaseScopeVerificationError):
        build_postgresql_registered_scope(source, identity)
