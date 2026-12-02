from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest

from app.services import postgresql_profiling_session_capture as capture
from app.services import postgresql_profiling_orchestration as orchestration
from app.models.postgresql_profiling_workload import (
    PostgreSQLProfilingWorkload,
)
from app.models.user import User


@pytest.fixture
def context():
    now = datetime.now(timezone.utc)

    snapshot = SimpleNamespace(
        connection_revision=1,
        tls_binding=SimpleNamespace(ca_sha256="a" * 64),
        config=SimpleNamespace(
            host="synthetic-db",
            host_address="192.0.2.10",
            port=5432,
            database="synthetic",
            username="reader",
        ),
    )

    row = [
        123,
        now,
        now - timedelta(minutes=5),
        "123456789",
        "synthetic",
        "reader",
        "192.0.2.10",
        5432,
    ]

    connection = MagicMock()
    connection.pgconn.ssl_in_use = True
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = row

    db = Mock()
    db.connection.return_value = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"),
        get_isolation_level=lambda: "READ COMMITTED",
    )

    return SimpleNamespace(
        connection=connection,
        cursor=cursor,
        snapshot=snapshot,
        row=row,
        db=db,
        factory=Mock(return_value=db),
        workload_id=uuid4(),
    )


def run(ctx):
    return capture.capture_and_commit_session_evidence(
        connection=ctx.connection,
        workload_id=ctx.workload_id,
        snapshot=ctx.snapshot,
        session_factory=ctx.factory,
    )


def test_capture_commits_actual_identity(context):
    run(context)

    evidence = context.db.add.call_args.args[0]

    assert evidence.workload_id == context.workload_id
    assert evidence.backend_pid == 123
    assert evidence.server_system_identifier == "123456789"
    assert evidence.source_ip == "192.0.2.10"
    assert evidence.ca_sha256 == "a" * 64

    context.db.flush.assert_called_once()
    context.db.commit.assert_called_once()
    context.db.close.assert_called_once()


@pytest.mark.parametrize(
    "index,value",
    [
        (0, 0),
        (1, None),
        (2, None),
        (3, "invalid"),
        (4, "different_database"),
        (5, "different_user"),
        (6, "192.0.2.11"),
        (7, 5433),
    ],
)
def test_identity_mismatch_prevents_commit(context, index, value):
    context.row[index] = value

    with pytest.raises(
        capture.PostgreSQLProfilingSessionCaptureError
    ):
        run(context)

    context.factory.assert_not_called()


def test_missing_tls_prevents_capture(context):
    context.connection.pgconn.ssl_in_use = False

    with pytest.raises(
        capture.PostgreSQLProfilingSessionCaptureError
    ):
        run(context)

    context.factory.assert_not_called()


def test_missing_identity_prevents_capture(context):
    context.cursor.fetchone.return_value = None

    with pytest.raises(
        capture.PostgreSQLProfilingSessionCaptureError
    ):
        run(context)

    context.factory.assert_not_called()


def test_commit_failure_rolls_back(context):
    context.db.commit.side_effect = RuntimeError(
        "synthetic sensitive detail"
    )

    with pytest.raises(
        capture.PostgreSQLProfilingSessionCaptureError
    ) as exc:
        run(context)

    context.db.rollback.assert_called_once()
    context.db.close.assert_called_once()
    assert "sensitive detail" not in str(exc.value)


def test_flush_failure_prevents_commit(context):
    context.db.flush.side_effect = RuntimeError("synthetic")

    with pytest.raises(
        capture.PostgreSQLProfilingSessionCaptureError
    ):
        run(context)

    context.db.commit.assert_not_called()
    context.db.rollback.assert_called_once()


def test_workload_lock_allows_foreign_key_check():
    from sqlalchemy.dialects import postgresql

    db = Mock()

    orchestration._locked(
        db, PostgreSQLProfilingWorkload, uuid4()
    )

    query = db.scalar.call_args.args[0]
    sql = str(query.compile(dialect=postgresql.dialect()))

    assert "FOR NO KEY UPDATE" in sql


def test_actor_lock_remains_for_update():
    from sqlalchemy.dialects import postgresql

    db = Mock()

    orchestration._locked(db, User, uuid4())

    query = db.scalar.call_args.args[0]
    sql = str(query.compile(dialect=postgresql.dialect()))

    assert "FOR UPDATE" in sql
    assert "FOR NO KEY UPDATE" not in sql


def test_model_registered():
    import app.db.base
    from app.db.session import Base

    assert (
        "postgresql_profiling_session_evidence"
        in Base.metadata.tables
    )
