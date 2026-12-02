"""Offline tests for protected profiling workload admission."""

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

import app.db.base
from app.models.postgresql_profiling_workload import (
    PostgreSQLProfilingWorkload,
)
from app.services import postgresql_profiling_workload_admission as admission
from app.services.data_quality_execution_admission_capacity import (
    require_locked_execution_capacity,
)


@pytest.fixture
def context(monkeypatch):
    ids = [uuid4() for _ in range(6)]
    user, source, scan, field, project, obj = ids

    monkeypatch.setattr(
        admission,
        "settings",
        SimpleNamespace(
            postgresql_profiling_execution_enabled=True,
            dq_execution_admission_enabled=True,
            dq_execution_max_concurrent=3,
        ),
    )

    db = MagicMock()
    db.new = []
    db.dirty = []
    db.deleted = []
    db.connection.return_value.dialect.name = "postgresql"
    db.connection.return_value.get_isolation_level.return_value = (
        "READ COMMITTED"
    )

    request = MagicMock()
    monkeypatch.setattr(
        admission,
        "authorize_postgresql_basic_profiling_request",
        request,
    )

    capacity = MagicMock(
        return_value=(
            SimpleNamespace(id=uuid4()),
            SimpleNamespace(id=uuid4()),
        )
    )
    monkeypatch.setattr(
        admission,
        "require_locked_execution_capacity",
        capacity,
    )

    rows = [
        SimpleNamespace(
            id=source,
            project_id=project,
            source_type="postgresql",
            is_active=True,
        ),
        SimpleNamespace(
            id=scan,
            data_source_id=source,
            scan_type="basic_profile",
            status="running",
        ),
        SimpleNamespace(id=field, source_object_id=obj),
        SimpleNamespace(id=obj, data_source_id=source),
        None,
    ]

    db.scalar.side_effect = rows

    return SimpleNamespace(
        db=db,
        request=request,
        capacity=capacity,
        rows=rows,
        kwargs=dict(
            db=db,
            user_id=user,
            data_source_id=source,
            scan_id=scan,
            data_field_id=field,
        ),
    )


def test_admission_stages_only_metadata(context):
    result = admission.stage_postgresql_profiling_workload(
        **context.kwargs
    )

    assert isinstance(result, UUID)
    assert context.request.call_count == 2
    context.capacity.assert_called_once_with(
        context.db,
        data_source_id=context.kwargs["data_source_id"],
        installation_limit=3,
    )

    workload = context.db.add.call_args.args[0]

    assert isinstance(workload, PostgreSQLProfilingWorkload)
    assert workload.id == result
    assert workload.ownership_state == "reserved"
    assert workload.scan_id == context.kwargs["scan_id"]
    assert workload.actor_user_id == context.kwargs["user_id"]

    context.db.flush.assert_called_once()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()

    statements = [
        call.args[0] for call in context.db.scalar.call_args_list
    ]
    assert all(
        statement._for_update_arg is not None
        for statement in statements[:4]
    )


@pytest.mark.parametrize(
    "setting",
    [
        "postgresql_profiling_execution_enabled",
        "dq_execution_admission_enabled",
    ],
)
def test_disabled_policy_blocks_admission(context, setting):
    setattr(admission.settings, setting, False)

    with pytest.raises(ValueError):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.request.assert_not_called()
    context.capacity.assert_not_called()
    context.db.add.assert_not_called()


@pytest.mark.parametrize(
    "key",
    ["user_id", "data_source_id", "scan_id", "data_field_id"],
)
def test_invalid_identity_rejected(context, key):
    context.kwargs[key] = "invalid"

    with pytest.raises(ValueError):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.db.connection.assert_not_called()
    context.db.add.assert_not_called()


@pytest.mark.parametrize(
    "attribute", ["new", "dirty", "deleted"]
)
def test_pending_mutations_rejected(context, attribute):
    setattr(context.db, attribute, [object()])

    with pytest.raises(ValueError, match="clean transaction"):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.capacity.assert_not_called()
    context.db.add.assert_not_called()


@pytest.mark.parametrize(
    "dialect,isolation",
    [
        ("sqlite", "SERIALIZABLE"),
        ("postgresql", "REPEATABLE READ"),
        ("postgresql", "SERIALIZABLE"),
    ],
)
def test_unsupported_transaction_rejected(context, dialect, isolation):
    connection = context.db.connection.return_value
    connection.dialect.name = dialect
    connection.get_isolation_level.return_value = isolation

    with pytest.raises(ValueError, match="READ COMMITTED"):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.capacity.assert_not_called()
    context.db.add.assert_not_called()


def test_request_denial_precedes_capacity(context):
    context.request.side_effect = ValueError("Denied")

    with pytest.raises(ValueError, match="Denied"):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.capacity.assert_not_called()
    context.db.add.assert_not_called()


def test_capacity_denial_prevents_staging(context):
    context.capacity.side_effect = ValueError("Capacity exhausted")

    with pytest.raises(ValueError, match="Capacity exhausted"):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.db.add.assert_not_called()
    context.db.flush.assert_not_called()


@pytest.mark.parametrize(
    "row,attribute,value",
    [
        (0, "is_active", False),
        (0, "source_type", "csv"),
        (1, "status", "completed"),
        (1, "scan_type", "full_profile"),
        (1, "data_source_id", uuid4()),
        (2, "id", uuid4()),
        (3, "data_source_id", uuid4()),
    ],
)
def test_changed_metadata_blocks_staging(
    context, row, attribute, value
):
    setattr(context.rows[row], attribute, value)

    with pytest.raises(ValueError):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.db.add.assert_not_called()


def test_duplicate_workload_rejected(context):
    context.rows[-1] = uuid4()
    context.db.scalar.side_effect = context.rows

    with pytest.raises(ValueError, match="duplicate"):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.db.add.assert_not_called()


def test_second_authorization_failure_blocks_staging(context):
    context.request.side_effect = [None, ValueError("Access changed")]

    with pytest.raises(ValueError, match="Access changed"):
        admission.stage_postgresql_profiling_workload(**context.kwargs)

    context.db.add.assert_not_called()


def test_shared_capacity_queries_count_both_workload_types():
    source_id = uuid4()
    db = MagicMock()

    db.connection.return_value.dialect.name = "postgresql"
    db.connection.return_value.get_isolation_level.return_value = (
        "READ COMMITTED"
    )

    db.scalar.side_effect = [
        SimpleNamespace(
            id=uuid4(),
            scope_type="installation",
            data_source_id=None,
            max_concurrent=3,
        ),
        SimpleNamespace(
            id=uuid4(),
            scope_type="source",
            data_source_id=source_id,
            max_concurrent=2,
        ),
    ]
    db.execute.return_value.scalar_one.return_value = 1

    require_locked_execution_capacity(
        db,
        data_source_id=source_id,
        installation_limit=3,
    )

    statements = [
        call.args[0] for call in db.execute.call_args_list
    ]

    assert len(statements) == 2

    for statement in statements:
        sql = str(statement.compile(dialect=postgresql.dialect()))

        assert "data_quality_execution_capacity_reservations" in sql
        assert "postgresql_profiling_workloads" in sql
        assert "'reserved'" in sql
        assert "'unresolved'" in sql

    source_query = statements[1].compile(
        dialect=postgresql.dialect()
    )

    assert source_id in source_query.params.values()


def test_workload_model_contains_no_credentials():
    columns = PostgreSQLProfilingWorkload.__table__.columns.keys()

    assert not any(
        token in name.lower()
        for name in columns
        for token in ("password", "secret", "credential")
    )


def test_workload_model_has_duplicate_protection():
    indexes = {
        index.name: index
        for index in PostgreSQLProfilingWorkload.__table__.indexes
    }

    assert indexes["uq_pg_workload_active_field"].unique
    assert indexes["uq_pg_workload_scan_field"].unique
