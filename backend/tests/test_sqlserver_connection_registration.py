from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.models.sqlserver_connection_identity import (
    SQLServerConnectionIdentity,
)
from app.services import sqlserver_connection_registration as service


@pytest.fixture
def context(monkeypatch):
    source = SimpleNamespace(
        id=uuid4(),
        project_id=uuid4(),
        source_type="sql_server",
        connection_mode="database",
        is_active=True,
    )

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    db.scalar.return_value = source
    db.get.return_value = None

    authorize = MagicMock()

    monkeypatch.setattr(
        service,
        "require_data_source_connection_manager",
        authorize,
    )

    return SimpleNamespace(
        db=db,
        source=source,
        user_id=uuid4(),
        authorize=authorize,
    )


def run(context, **changes):
    arguments = {
        "user_id": context.user_id,
        "data_source_id": context.source.id,
        "host": "sql.internal",
        "port": 1433,
        "database_name": "synthetic",
        "expected_revision": 0,
    }

    arguments.update(changes)

    return service.stage_sqlserver_connection_registration(
        context.db, **arguments
    )


def existing(context):
    identity = SQLServerConnectionIdentity(
        data_source_id=context.source.id,
        host="sql.internal",
        port=1433,
        database_name="synthetic",
        connection_revision=3,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_trust_sha256="a" * 64,
    )

    context.db.get.return_value = identity
    return identity


def test_new_registration(context):
    result = run(context)

    assert result.connection_revision == 1
    assert result.is_verified is False
    assert result.verified_at is None
    assert result.verified_trust_sha256 is None

    context.db.add.assert_called_once_with(result)
    context.db.flush.assert_called_once()
    context.db.commit.assert_not_called()


def test_parent_locked(context):
    run(context)

    statement = context.db.scalar.call_args.args[0]
    assert "FOR UPDATE" in str(statement)


def test_host_normalized(context):
    assert run(context, host="SQL.INTERNAL").host == "sql.internal"


@pytest.mark.parametrize("changes", [
    {"host": "new.internal"},
    {"port": 1444},
    {"database_name": "another_database"},
])
def test_changed_destination_invalidates_verification(
    context, changes
):
    identity = existing(context)

    result = run(
        context, expected_revision=3, **changes
    )

    assert result is identity
    assert result.connection_revision == 4
    assert result.is_verified is False
    assert result.verified_at is None
    assert result.verified_trust_sha256 is None

    context.db.commit.assert_not_called()


def test_unchanged_destination(context):
    identity = existing(context)
    result = run(context, expected_revision=3)

    assert result is identity
    assert result.connection_revision == 3
    assert result.is_verified is True
    assert result.verified_trust_sha256 == "a" * 64


@pytest.mark.parametrize("revision", [0, 1, 2, 4])
def test_stale_revision(context, revision):
    existing(context)

    with pytest.raises(HTTPException) as error:
        run(context, expected_revision=revision)

    assert error.value.status_code == 409
    context.db.flush.assert_not_called()


def test_missing_registration_revision_conflict(context):
    with pytest.raises(HTTPException) as error:
        run(context, expected_revision=1)

    assert error.value.status_code == 409


@pytest.mark.parametrize("status", [403, 404])
def test_unauthorized(context, status):
    context.authorize.side_effect = HTTPException(
        status_code=status, detail="Denied"
    )

    with pytest.raises(HTTPException) as error:
        run(context)

    assert error.value.status_code == status
    context.db.get.assert_not_called()
    context.db.add.assert_not_called()


@pytest.mark.parametrize("attribute,value", [
    ("source_type", "postgresql"),
    ("connection_mode", "file"),
    ("is_active", False),
])
def test_invalid_source(context, attribute, value):
    setattr(context.source, attribute, value)

    with pytest.raises(HTTPException) as error:
        run(context)

    assert error.value.status_code == 400


def test_missing_source(context):
    context.db.scalar.return_value = None

    with pytest.raises(HTTPException) as error:
        run(context)

    assert error.value.status_code == 404


@pytest.mark.parametrize("host", [
    "",
    " sql.internal",
    "sql.internal ",
    "sql..internal",
    "-sql.internal",
    "sql-.internal",
    "sql.internal,1433",
    "sql.internal;Encrypt=no",
    "sql.internal\\instance",
    "sql.internal\x00",
    "a" * 64 + ".internal",
])
def test_invalid_host(context, host):
    with pytest.raises(HTTPException) as error:
        run(context, host=host)

    assert error.value.status_code == 400
    context.db.add.assert_not_called()


@pytest.mark.parametrize("port", [0, -1, 65536, True, "1433"])
def test_invalid_port(context, port):
    with pytest.raises(HTTPException):
        run(context, port=port)


@pytest.mark.parametrize("database", [
    "", " ", " synthetic", "synthetic ",
    "synthetic\x00", "synthetic\n", "a" * 129,
])
def test_invalid_database(context, database):
    with pytest.raises(HTTPException):
        run(context, database_name=database)


@pytest.mark.parametrize("revision", [-1, True, "0", None])
def test_invalid_revision(context, revision):
    with pytest.raises(HTTPException):
        run(context, expected_revision=revision)

    context.db.scalar.assert_not_called()


def test_sqlite_rejected(context):
    context.db.get_bind.return_value.dialect.name = "sqlite"

    with pytest.raises(HTTPException) as error:
        run(context)

    assert error.value.status_code == 503
    context.db.scalar.assert_not_called()


def test_model_has_no_credentials():
    names = set(SQLServerConnectionIdentity.__table__.columns.keys())

    assert "password" not in names
    assert "username" not in names
    assert "connection_string" not in names
