"""Offline orchestration boundary tests."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.services import postgresql_profiling_orchestration as service
from app.services.data_quality_execution_admission_capacity import (
    require_locked_execution_capacity,
)
from app.models.scan import Scan


def request():
    return dict(
        user_id=uuid4(),
        data_source_id=uuid4(),
        scan_id=uuid4(),
        data_field_id=uuid4(),
        username="approved_reader",
        password=SecretStr("synthetic-test-password"),
        session_token=SecretStr("synthetic-session-token"),
    )


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(
        service,
        "require_postgresql_profiling_execution_enabled",
        Mock(),
    )


def test_disabled_gate_prevents_admission(monkeypatch):
    gate = Mock(side_effect=ValueError("disabled"))
    transaction = Mock()

    monkeypatch.setattr(
        service,
        "require_postgresql_profiling_execution_enabled",
        gate,
    )
    monkeypatch.setattr(
        service, "run_coordinator_transaction", transaction
    )

    with pytest.raises(ValueError, match="disabled"):
        service.execute_basic_postgresql_profiling(**request())

    transaction.assert_not_called()


@pytest.mark.parametrize(
    "password",
    [None, "", "plaintext", SecretStr("")],
)
def test_invalid_credentials_prevent_admission(
    monkeypatch, enabled, password
):
    transaction = Mock()
    monkeypatch.setattr(
        service, "run_coordinator_transaction", transaction
    )

    args = request()
    args["password"] = password

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service.execute_basic_postgresql_profiling(**args)

    transaction.assert_not_called()


def test_admission_failure_prevents_execution(monkeypatch, enabled):
    transaction = Mock(
        side_effect=RuntimeError("synthetic internal detail")
    )
    execution = Mock()

    monkeypatch.setattr(
        service, "run_coordinator_transaction", transaction
    )
    monkeypatch.setattr(
        service, "_stage_successful_execution", execution
    )

    with pytest.raises(
        service.PostgreSQLProfilingOrchestrationError,
        match="admission failed",
    ):
        service.execute_basic_postgresql_profiling(**request())

    execution.assert_not_called()
    assert transaction.call_count == 1


def test_two_independent_transaction_stages(monkeypatch, enabled):
    workload_id = uuid4()
    result_id = uuid4()
    admission_db = Mock()
    execution_db = Mock()
    events = []

    def transaction(*, session_factory, stage):
        assert session_factory is service.SessionLocal

        if not events:
            value = stage(admission_db)
            events.append("admission_committed")
            return value

        assert events == ["admission_committed"]
        value = stage(execution_db)
        events.append("execution_committed")
        return value

    admit = Mock(return_value=workload_id)
    execute = Mock(return_value=result_id)

    monkeypatch.setattr(
        service, "_require_transaction", Mock()
    )
    monkeypatch.setattr(
        service, "stage_postgresql_profiling_workload", admit
    )
    monkeypatch.setattr(
        service, "_stage_successful_execution", execute
    )
    monkeypatch.setattr(
        service, "run_coordinator_transaction", transaction
    )

    args = request()

    monkeypatch.setattr(
        service,
        "lock_existing_execution_capacity_controls",
        Mock(),
    )

    project_id = uuid4()

    monkeypatch.setattr(
        service,
        "_require_session_authority",
        Mock(return_value=project_id),
    )

    monkeypatch.setattr(
        service,
        "_locked",
        Mock(return_value=SimpleNamespace(
            project_id=project_id,
            connection_mode="database",
        )),
    )

    monkeypatch.setattr(
        service, "_run_measurement_transaction", transaction
    )

    assert service.execute_basic_postgresql_profiling(
        **args
    ) == result_id

    assert events == [
        "admission_committed", "execution_committed"
    ]
    assert admit.call_args.kwargs["db"] is admission_db
    assert execute.call_args.kwargs["db"] is execution_db
    assert execute.call_args.kwargs["workload_id"] == workload_id
    assert execute.call_args.kwargs["password"] is args["password"]


def test_uncertain_execution_does_not_retry(monkeypatch, enabled):
    transaction = Mock(
        side_effect=[
            uuid4(),
            RuntimeError("synthetic sensitive driver detail"),
        ]
    )

    monkeypatch.setattr(
        service, "run_coordinator_transaction", transaction
    )

    monkeypatch.setattr(
        service, "_run_measurement_transaction", transaction
    )

    with pytest.raises(
        service.PostgreSQLProfilingOrchestrationError,
        match="outcome requires investigation",
    ) as exc:
        service.execute_basic_postgresql_profiling(**request())

    assert transaction.call_count == 2
    assert "sensitive driver detail" not in str(exc.value)


@pytest.mark.parametrize(
    "dialect,isolation",
    [
        ("sqlite", "SERIALIZABLE"),
        ("postgresql", "REPEATABLE READ"),
        ("postgresql", "SERIALIZABLE"),
    ],
)
def test_shared_capacity_rejects_unsafe_isolation(
    dialect, isolation
):
    db = Mock()
    db.connection.return_value = SimpleNamespace(
        dialect=SimpleNamespace(name=dialect),
        get_isolation_level=lambda: isolation,
    )

    with pytest.raises(ValueError, match="READ COMMITTED"):
        require_locked_execution_capacity(
            db,
            data_source_id=uuid4(),
            installation_limit=1,
        )

    db.scalar.assert_not_called()
    db.execute.assert_not_called()


def test_scan_constraint_matches_migration():
    constraints = {
        constraint.name: constraint
        for constraint in Scan.__table__.constraints
    }

    constraint = constraints[
        "uq_pg_workload_scan_source_identity"
    ]

    assert list(constraint.columns.keys()) == [
        "id", "data_source_id"
    ]


def profile(**changes):
    values = dict(
        row_count=10,
        null_count=2,
        distinct_count=None,
        minimum_value=None,
        maximum_value=None,
        minimum_length=None,
        maximum_length=None,
    )
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.mark.parametrize(
    "changes",
    [
        {"row_count": -1},
        {"null_count": -1},
        {"null_count": 11},
        {"row_count": True},
        {"null_count": True},
        {"distinct_count": 4},
        {"minimum_value": "unexpected"},
        {"maximum_length": 10},
    ],
)
def test_invalid_aggregate_rejected(changes):
    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_profile_counts(profile(**changes))


def test_valid_aggregate_accepted():
    service._require_profile_counts(profile())


def test_empty_aggregate_accepted():
    service._require_profile_counts(
        profile(row_count=0, null_count=0)
    )


@pytest.fixture
def execution_context(monkeypatch, enabled):
    args = request()
    project_id = uuid4()
    object_id = uuid4()
    workload_id = uuid4()
    result_id = uuid4()

    source = SimpleNamespace(
        project_id=project_id,
        connection_mode="database",
    )
    scan = SimpleNamespace()
    field = SimpleNamespace(
        source_object_id=object_id,
        field_name="field_a",
    )
    source_object = SimpleNamespace(
        id=object_id,
        data_source_id=args["data_source_id"],
        schema_name="public",
        object_name="synthetic_table",
    )
    workload = SimpleNamespace(
        id=workload_id,
        project_id=project_id,
        source_object_id=object_id,
        actor_user_id=args["user_id"],
        data_source_id=args["data_source_id"],
        scan_id=args["scan_id"],
        data_field_id=args["data_field_id"],
        ownership_state="reserved",
        released_at=None,
        release_reason=None,
        release_evidence_reference=None,
    )

    rows = {
        service.DataSource: source,
        service.Scan: scan,
        service.DataField: field,
        service.SourceObject: source_object,
        service.PostgreSQLProfilingWorkload: workload,
    }

    db = Mock()
    db.no_autoflush = nullcontext()

    monkeypatch.setattr(
        service, "_require_transaction", Mock()
    )
    monkeypatch.setattr(
        service, "_locked",
        lambda db, model, identity: rows[model],
    )

    monkeypatch.setattr(
        service,
        "lock_existing_execution_capacity_controls",
        Mock(),
    )

    monkeypatch.setattr(
        service,
        "_require_session_authority",
        Mock(return_value=project_id),
    )

    snapshot = SimpleNamespace(
        config=object(), tls_binding=object()
    )
    approval = object()

    parent = Mock()
    parent.request = Mock()
    parent.connection = Mock(return_value=snapshot)
    parent.revalidate = Mock()
    parent.approval = Mock(return_value=approval)
    parent.credentials = Mock(return_value=args["password"])
    parent.measure = Mock(return_value=profile())
    parent.persist = Mock(
        return_value=SimpleNamespace(id=result_id)
    )

    mapping = {
        "authorize_postgresql_basic_profiling_request": "request",
        "authorize_postgresql_profiling_connection": "connection",
        "revalidate_postgresql_profiling_connection": "revalidate",
        "require_postgresql_profiling_account_approval": "approval",
        "prepare_postgresql_profiling_credentials": "credentials",
        "profile_postgresql_field": "measure",
        "persist_postgresql_field_profile": "persist",
    }

    for name, mock_name in mapping.items():
        monkeypatch.setattr(
            service, name, getattr(parent, mock_name)
        )

    return SimpleNamespace(
        args=args,
        db=db,
        workload=workload,
        workload_id=workload_id,
        result_id=result_id,
        parent=parent,
        snapshot=snapshot,
    )


def execute_stage(ctx):
    return service._stage_successful_execution(
        db=ctx.db,
        workload_id=ctx.workload_id,
        **ctx.args,
    )


def test_success_persists_then_releases(execution_context):
    ctx = execution_context

    assert execute_stage(ctx) == ctx.result_id

    names = [call[0] for call in ctx.parent.mock_calls]

    assert names == [
        "request",
        "connection",
        "revalidate",
        "approval",
        "credentials",
        "request",
        "measure",
        "persist",
    ]

    assert ctx.workload.ownership_state == "released"
    assert ctx.workload.release_reason == "aggregate_profile_completed"
    assert ctx.workload.release_evidence_reference == (
        f"profiling_result:{ctx.result_id}"
    )

    kwargs = ctx.parent.measure.call_args.kwargs

    assert kwargs["protected_password"] is ctx.args["password"]
    assert kwargs["tls_binding"] is ctx.snapshot.tls_binding
    assert kwargs["include_distinct"] is False
    assert kwargs["statement_timeout_ms"] == 30000
    assert "password" not in kwargs

    ctx.db.flush.assert_called_once()


@pytest.mark.parametrize(
    "boundary",
    [
        "request",
        "connection",
        "revalidate",
        "approval",
        "credentials",
    ],
)
def test_authorization_failure_blocks_source(
    execution_context, boundary
):
    ctx = execution_context
    getattr(ctx.parent, boundary).side_effect = ValueError(
        "authorization denied"
    )

    with pytest.raises(ValueError, match="authorization denied"):
        execute_stage(ctx)

    ctx.parent.measure.assert_not_called()
    ctx.parent.persist.assert_not_called()
    assert ctx.workload.ownership_state == "reserved"


@pytest.mark.parametrize("state", ["released", "unresolved"])
def test_nonreserved_workload_blocks_source(
    execution_context, state
):
    ctx = execution_context
    ctx.workload.ownership_state = state

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        execute_stage(ctx)

    ctx.parent.measure.assert_not_called()


def test_wrong_actor_blocks_source(execution_context):
    ctx = execution_context
    ctx.workload.actor_user_id = uuid4()

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        execute_stage(ctx)

    ctx.parent.measure.assert_not_called()


def test_connector_failure_retains_capacity(execution_context):
    ctx = execution_context
    ctx.parent.measure.side_effect = ConnectionError(
        "uncertain source termination"
    )

    with pytest.raises(ConnectionError):
        execute_stage(ctx)

    ctx.parent.persist.assert_not_called()
    assert ctx.workload.ownership_state == "reserved"
    assert ctx.workload.released_at is None


def test_persistence_failure_retains_capacity(execution_context):
    ctx = execution_context
    ctx.parent.persist.side_effect = RuntimeError(
        "persistence failure"
    )

    with pytest.raises(RuntimeError):
        execute_stage(ctx)

    assert ctx.workload.ownership_state == "reserved"
    assert ctx.workload.released_at is None
