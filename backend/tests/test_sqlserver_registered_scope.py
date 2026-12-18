"""Offline regression for SQL Server registered scope."""

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from uuid import uuid4

import pytest

import app.db.base

from app.models.data_source import DataSource
from app.models.sqlserver_connection_identity import (
    SQLServerConnectionIdentity,
)
from app.services.database_scope_verification import (
    DatabaseScopeVerificationError,
    RegisteredDatabaseScope,
)
from app.services.sqlserver_registered_scope import (
    build_sqlserver_registered_scope,
)


@pytest.fixture
def registration():
    source = DataSource(
        id=uuid4(),
        project_id=uuid4(),
        source_type="sql_server",
        connection_mode="database",
        is_active=True,
    )

    identity = SQLServerConnectionIdentity(
        data_source_id=source.id,
        host="sql-test.internal",
        port=1433,
        database_name="synthetic_inventory",
        connection_revision=3,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_trust_sha256="a" * 64,
    )

    return source, identity


def test_valid_sqlserver_registration(registration):
    source, identity = registration

    result = build_sqlserver_registered_scope(source, identity)

    assert isinstance(result, RegisteredDatabaseScope)
    assert result.project_id == source.project_id
    assert result.data_source_id == source.id
    assert result.source_type == "sql_server"
    assert result.connection_revision == 3
    assert result.host == identity.host
    assert result.port == 1433
    assert result.database_name == identity.database_name
    assert result.trust_fingerprint == "a" * 64


def test_scope_is_immutable(registration):
    result = build_sqlserver_registered_scope(*registration)

    with pytest.raises(FrozenInstanceError):
        result.port = 2000


def test_scope_repr_excludes_sensitive_registration(registration):
    result = build_sqlserver_registered_scope(*registration)

    assert "sql-test.internal" not in repr(result)
    assert "synthetic_inventory" not in repr(result)
    assert "a" * 64 not in repr(result)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("is_active", False),
        ("is_active", None),
        ("source_type", "postgresql"),
        ("source_type", "sqlserver"),
        ("connection_mode", "file"),
        ("project_id", None),
        ("project_id", "invalid-project"),
        ("id", None),
    ],
)
def test_invalid_source_rejected(registration, attribute, value):
    source, identity = registration
    setattr(source, attribute, value)

    with pytest.raises(DatabaseScopeVerificationError):
        build_sqlserver_registered_scope(source, identity)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("data_source_id", uuid4()),
        ("is_verified", False),
        ("is_verified", None),
        ("verified_at", None),
        ("verified_at", datetime(2026, 1, 1)),
        ("connection_revision", 0),
        ("connection_revision", -1),
        ("connection_revision", True),
        ("host", ""),
        ("host", " sql-test.internal"),
        ("host", "sql-test.internal\n"),
        ("host", "x" * 254),
        ("port", 0),
        ("port", 65536),
        ("port", True),
        ("database_name", ""),
        ("database_name", "inventory "),
        ("database_name", "x" * 129),
        ("verified_trust_sha256", None),
        ("verified_trust_sha256", "a" * 63),
        ("verified_trust_sha256", "z" * 64),
        ("verified_trust_sha256", "A" * 64),
    ],
)
def test_invalid_identity_rejected(registration, attribute, value):
    source, identity = registration
    setattr(identity, attribute, value)

    with pytest.raises(DatabaseScopeVerificationError):
        build_sqlserver_registered_scope(source, identity)


def test_missing_source_rejected(registration):
    _, identity = registration

    with pytest.raises(DatabaseScopeVerificationError):
        build_sqlserver_registered_scope(None, identity)


def test_missing_identity_rejected(registration):
    source, _ = registration

    with pytest.raises(DatabaseScopeVerificationError):
        build_sqlserver_registered_scope(source, None)


def test_registration_error_is_sanitized(registration):
    source, identity = registration

    identity.host = "sensitive-host-value\n"
    identity.database_name = "private-inventory"

    with pytest.raises(DatabaseScopeVerificationError) as caught:
        build_sqlserver_registered_scope(source, identity)

    assert str(caught.value) == (
        "Trusted SQL Server registration is unavailable."
    )
    assert "sensitive-host-value" not in str(caught.value)
    assert "private-inventory" not in str(caught.value)
    assert caught.value.__suppress_context__ is True
