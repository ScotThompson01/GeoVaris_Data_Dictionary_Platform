from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.services import protected_postgresql_discovery as service


@pytest.fixture
def context(monkeypatch):
    source = DataSource(
        id=uuid4(),
        project_id=uuid4(),
        name="Synthetic",
        source_type="postgresql",
        connection_mode="database",
        is_active=True,
    )

    identity = PostgreSQLConnectionIdentity(
        data_source_id=source.id,
        host="pg.internal",
        port=5432,
        database_name="synthetic",
        connection_revision=1,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_ca_sha256="a" * 64,
    )

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    db.scalar.side_effect = [source, identity]

    authorize = MagicMock()
    policy = MagicMock()
    destination = MagicMock()
    resolve = MagicMock(return_value="192.0.2.10")

    binding = SimpleNamespace(ca_sha256="a" * 64)
    capture = MagicMock(return_value=binding)

    options = MagicMock(
        return_value=nullcontext({"host": "pg.internal"})
    )

    connection = MagicMock()
    connection.pgconn.ssl_in_use = True

    cursor = MagicMock()
    connection.cursor.return_value = nullcontext(cursor)

    connect = MagicMock(
        return_value=nullcontext(connection)
    )

    observed = (
        "synthetic",
        "reader",
        "reader",
        "192.0.2.10",
        5432,
        "123456789",
        "16384",
        "on",
        "repeatable read",
    )

    cursor.fetchone.return_value = observed
    cursor.fetchall.return_value = []

    monkeypatch.setattr(
        service, "require_data_source_connection_manager",
        authorize,
    )
    monkeypatch.setattr(
        service, "require_postgresql_verification_configuration",
        policy,
    )
    monkeypatch.setattr(
        service, "require_approved_postgresql_destination",
        destination,
    )
    monkeypatch.setattr(
        service, "resolve_approved_postgresql_ip", resolve
    )
    monkeypatch.setattr(
        service, "capture_postgresql_tls_binding", capture
    )
    monkeypatch.setattr(
        service, "protected_postgresql_connection_options",
        options,
    )
    monkeypatch.setattr(service.psycopg, "connect", connect)

    return SimpleNamespace(
        db=db,
        source=source,
        identity=identity,
        authorize=authorize,
        policy=policy,
        destination=destination,
        resolve=resolve,
        capture=capture,
        binding=binding,
        options=options,
        connection=connection,
        cursor=cursor,
        connect=connect,
        observed=observed,
        user_id=uuid4(),
    )


def run(context, **changes):
    arguments = {
        "user_id": context.user_id,
        "data_source_id": context.source.id,
        "username": "reader",
        "password": SecretStr("synthetic-test-password"),
    }

    arguments.update(changes)

    return service.observe_protected_postgresql(
        context.db, **arguments
    )


def test_single_protected_connection(context):
    result = run(context)

    assert result.principal == "reader"
    assert result.server_identity == "123456789"
    assert result.database_identity == "16384"
    assert result.history_eligible is False

    context.connect.assert_called_once()
    context.connection.cursor.assert_called_once()
    context.connection.rollback.assert_called_once()
    context.db.commit.assert_not_called()

    config = context.options.call_args.kwargs["config"]

    assert config.ssl_mode == "verify-full"
    assert config.host_address == "192.0.2.10"

    for call in context.db.scalar.call_args_list:
        assert "FOR UPDATE" in str(call.args[0])


def test_transaction_read_only(context):
    run(context)

    query = context.cursor.execute.call_args_list[0].args[0]

    assert "REPEATABLE READ, READ ONLY" in query


def test_unauthorized_never_connects(context):
    context.authorize.side_effect = HTTPException(
        status_code=403, detail="Denied"
    )

    with pytest.raises(HTTPException):
        run(context)

    context.connect.assert_not_called()


def test_unverified_registration(context):
    context.identity.is_verified = False

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)

    context.connect.assert_not_called()


def test_changed_ca_rejected(context):
    context.binding.ca_sha256 = "b" * 64

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)

    context.connect.assert_not_called()


def test_destination_denied(context):
    context.destination.side_effect = ValueError("Denied")

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)

    context.connect.assert_not_called()


def test_dns_policy_denied(context):
    context.resolve.side_effect = ValueError("Denied")

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)

    context.connect.assert_not_called()


def test_tls_required(context):
    context.connection.pgconn.ssl_in_use = False

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)

    context.cursor.execute.assert_not_called()


@pytest.mark.parametrize("index,value", [
    (0, "different_database"),
    (1, "different_principal"),
    (2, "different_session_principal"),
    (3, "192.0.2.11"),
    (4, 5433),
    (5, ""),
    (5, "invalid"),
    (6, ""),
    (6, "0"),
    (7, "off"),
    (8, "read committed"),
])
def test_identity_mismatch(context, index, value):
    observed = list(context.observed)
    observed[index] = value

    context.cursor.fetchone.return_value = tuple(observed)

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)

    context.cursor.fetchall.assert_not_called()


def test_identity_changed_during_discovery(context):
    changed = list(context.observed)
    changed[5] = "987654321"

    context.cursor.fetchone.side_effect = [
        context.observed,
        tuple(changed),
    ]

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)


def test_ca_changed_during_discovery(context):
    context.capture.side_effect = [
        context.binding,
        SimpleNamespace(ca_sha256="b" * 64),
    ]

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)


def test_destination_changed_during_discovery(context):
    context.resolve.side_effect = [
        "192.0.2.10", "192.0.2.11"
    ]

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)


def test_metadata_uses_verified_cursor(context, monkeypatch):
    context.cursor.fetchall.return_value = [
        ("public", "customers", "table")
    ]

    fields = MagicMock(return_value=[])

    monkeypatch.setattr(
        service.PostgreSQLConnector,
        "_discover_fields",
        fields,
    )

    result = run(context)

    assert len(result.objects) == 1
    assert result.objects[0].native_name == "public.customers"

    assert fields.call_args.kwargs["cursor"] is context.cursor

    context.connect.assert_called_once()


def test_object_limit(context):
    context.cursor.fetchall.return_value = [
        ("public", "synthetic", "table")
    ] * 10001

    with pytest.raises(
        service.ProtectedDiscoveryError,
        match="object limit",
    ):
        run(context)


@pytest.mark.parametrize("changes", [
    {"password": None},
    {"password": "plaintext"},
    {"password": SecretStr("")},
    {"username": ""},
    {"username": "reader\n"},
    {"connect_timeout_seconds": 0},
    {"connect_timeout_seconds": True},
    {"statement_timeout_ms": 0},
    {"statement_timeout_ms": 300001},
])
def test_invalid_request(context, changes):
    with pytest.raises(service.ProtectedDiscoveryError):
        run(context, **changes)

    context.connect.assert_not_called()


def test_driver_error_sanitized(context):
    context.connect.side_effect = RuntimeError(
        "SyntheticSensitiveValue"
    )

    with pytest.raises(service.ProtectedDiscoveryError) as error:
        run(context)

    assert "SyntheticSensitiveValue" not in str(error.value)


def test_observation_repr_hides_identity(context):
    result = run(context)

    assert "reader" not in repr(result)
    assert "pg.internal" not in repr(result)
    assert "192.0.2.10" not in repr(result)


def test_sqlite_locking_rejected(context):
    context.db.get_bind.return_value.dialect.name = "sqlite"

    with pytest.raises(service.ProtectedDiscoveryError):
        run(context)

    context.connect.assert_not_called()
