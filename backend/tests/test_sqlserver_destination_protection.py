"""SQL Server destination protection and governance regression."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

import app.db.base

from app.services import sqlserver_connection_registration as service


@pytest.fixture
def context():
    source = SimpleNamespace(
        id=uuid4(),
        project_id=uuid4(),
        source_type="sql_server",
        connection_mode="database",
        is_active=True,
    )

    identity = SimpleNamespace(
        data_source_id=source.id,
        host="sql-test",
        port=1433,
        database_name="synthetic",
        connection_revision=3,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_trust_sha256="a" * 64,
    )

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    db.scalar.return_value = source
    db.get.return_value = identity
    db.scalars.return_value = []

    arguments = {
        "user_id": uuid4(),
        "data_source_id": source.id,
        "host": "sql-test",
        "port": 1433,
        "database_name": "synthetic",
        "expected_revision": 3,
    }

    return db, source, identity, arguments


def register(context, **changes):
    db, source, identity, arguments = context
    supplied = {**arguments, **changes}

    with patch.object(
        service,
        "require_data_source_connection_manager",
    ):
        return service.stage_sqlserver_connection_registration(
            db,
            **supplied,
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "sql-replacement"},
        {"port": 1444},
        {"database_name": "replacement"},
        {"database_name": "SYNTHETIC"},
        {"host": "other-server", "port": 1555},
        {"host": "other-server", "database_name": "other"},
    ],
)
def test_populated_destination_change_rejected(context, changes):
    db, source, identity, arguments = context
    original = vars(identity).copy()
    db.scalars.return_value = [uuid4()]

    with pytest.raises(HTTPException) as caught:
        register(context, **changes)

    assert caught.value.status_code == 409
    assert vars(identity) == original
    db.add.assert_not_called()
    db.commit.assert_not_called()
    db.delete.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "sql-replacement"},
        {"port": 1444},
        {"database_name": "replacement"},
    ],
)
def test_empty_destination_can_change(context, changes):
    db, source, identity, arguments = context

    result = register(context, **changes)

    assert result.connection_revision == 4
    assert result.is_verified is False
    assert result.verified_at is None
    assert result.verified_trust_sha256 is None

    db.scalars.assert_called_once()
    db.commit.assert_not_called()


def test_populated_identical_destination_allowed(context):
    db, source, identity, arguments = context
    db.scalars.return_value = [uuid4()]

    result = register(context)

    assert result is identity
    assert result.connection_revision == 3
    assert result.is_verified is True

    db.scalars.assert_not_called()
    db.commit.assert_not_called()


def test_normalized_hostname_remains_same_destination(context):
    db, source, identity, arguments = context
    db.scalars.return_value = [uuid4()]

    result = register(context, host="SQL-TEST")

    assert result.connection_revision == 3
    assert result.is_verified is True
    db.scalars.assert_not_called()


def test_populated_initial_registration_rejected(context):
    db, source, identity, arguments = context
    db.get.return_value = None
    db.scalars.return_value = [uuid4()]

    with pytest.raises(HTTPException) as caught:
        register(context, expected_revision=0)

    assert caught.value.status_code == 409
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_empty_initial_registration_allowed(context):
    db, source, identity, arguments = context
    db.get.return_value = None

    result = register(context, expected_revision=0)

    assert result.data_source_id == source.id
    assert result.connection_revision == 1
    assert result.is_verified is False

    db.add.assert_called_once()
    db.commit.assert_not_called()


def test_stale_revision_checked_before_destination(context):
    db, source, identity, arguments = context
    db.scalars.return_value = [uuid4()]

    with pytest.raises(HTTPException) as caught:
        register(
            context,
            expected_revision=2,
            database_name="replacement",
        )

    assert caught.value.status_code == 409
    db.scalars.assert_not_called()


def test_unauthorized_request_cannot_inspect_metadata(context):
    db, source, identity, arguments = context

    with patch.object(
        service,
        "require_data_source_connection_manager",
        side_effect=HTTPException(status_code=403),
    ):
        with pytest.raises(HTTPException) as caught:
            service.stage_sqlserver_connection_registration(
                db,
                **arguments,
            )

    assert caught.value.status_code == 403
    db.get.assert_not_called()
    db.scalars.assert_not_called()


def test_existence_query_is_scoped_and_limited(context):
    db, source, identity, arguments = context

    register(context, database_name="replacement")

    statement = db.scalars.call_args.args[0]
    sql = str(statement).lower()

    assert "source_objects" in sql
    assert "data_source_id" in sql
    assert "limit" in sql

    parameters = statement.compile().params

    assert source.id in parameters.values()


def test_metadata_lookup_failure_prevents_mutation(context):
    db, source, identity, arguments = context
    original = vars(identity).copy()

    db.scalars.side_effect = RuntimeError("synthetic lookup failure")

    with pytest.raises(RuntimeError):
        register(context, host="replacement")

    assert vars(identity) == original
    db.commit.assert_not_called()


def test_pending_source_object_flushed_before_lookup(context):
    db, source, identity, arguments = context

    pending = service.SourceObject(
        data_source_id=source.id,
        schema_name="dbo",
        object_name="synthetic_customers",
        object_type="table",
    )

    db.new = [pending]
    db.dirty = []
    db.deleted = []

    events = []

    def flush_pending():
        events.append("flush")

    def lookup_after_flush(statement):
        events.append("lookup")
        return [uuid4()]

    db.flush.side_effect = flush_pending
    db.scalars.side_effect = lookup_after_flush

    original = vars(identity).copy()

    with pytest.raises(HTTPException) as caught:
        register(context, database_name="replacement")

    assert caught.value.status_code == 409
    assert events == ["flush", "lookup"]
    assert vars(identity) == original

    db.flush.assert_called_once()
    db.commit.assert_not_called()
    db.delete.assert_not_called()


def test_conflict_does_not_disclose_object_identity(context):
    db, source, identity, arguments = context
    synthetic_id = uuid4()
    db.scalars.return_value = [synthetic_id]

    with pytest.raises(HTTPException) as caught:
        register(context, database_name="private-finance")

    assert caught.value.status_code == 409
    assert str(synthetic_id) not in caught.value.detail
    assert "private-finance" not in caught.value.detail
