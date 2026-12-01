"""Protected success-finalization staging contract.

Internal transaction staging only. No source measurement, commits,
capacity releases, or API activation are permitted.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from app.services.data_quality_execution_protected_success import (
    stage_protected_successful_execution,
)


def make_context():
    project_id = uuid4()
    execution_id = uuid4()
    actor_user_id = uuid4()
    rule_id = uuid4()
    source_id = uuid4()
    ownership_id = uuid4()

    execution = SimpleNamespace(
        id=execution_id,
        project_id=project_id,
        rule_id=rule_id,
        status="running",
    )
    ownership = SimpleNamespace(
        id=ownership_id,
        execution_id=execution_id,
        project_id=project_id,
        rule_id=rule_id,
        data_source_id=source_id,
        ownership_state="reserved",
    )
    installation = SimpleNamespace(id=uuid4())
    source = SimpleNamespace(id=uuid4())

    reservations = [
        SimpleNamespace(
            reservation_state="reserved",
            reservation_scope="installation",
            capacity_control_id=installation.id,
        ),
        SimpleNamespace(
            reservation_state="reserved",
            reservation_scope="source",
            capacity_control_id=source.id,
        ),
    ]
    snapshot = PostgreSQLExecutionConnectionSnapshot(
        config=SimpleNamespace(
            host="approved.internal",
            port=5432,
            database="approved_db",
            host_address="192.0.2.10",
        ),
        connection_revision=7,
        tls_binding=TLS_BINDING,
    )
    return SimpleNamespace(
        project_id=project_id,
        execution_id=execution_id,
        actor_user_id=actor_user_id,
        source_id=source_id,
        execution=execution,
        installation=installation,
        source=source,
        ownership=ownership,
        reservations=reservations,
        snapshot=snapshot,
        measurement=SimpleNamespace(
            total_count=10,
            passing_count=9,
            violation_count=1,
        ),
        completed_at=datetime(
            2026, 11, 9, 17, 0, tzinfo=timezone.utc
        ),
    )


def invoke(db, ctx):
    return stage_protected_successful_execution(
        db,
        project_id=ctx.project_id,
        execution_id=ctx.execution_id,
        actor_user_id=ctx.actor_user_id,
        expected_source_id=ctx.source_id,
        connection_snapshot=ctx.snapshot,
        measurement=ctx.measurement,
        completed_at=ctx.completed_at,
    )


def test_protection_and_connection_checks_precede_outcome_staging():
    ctx = make_context()
    db = Mock()
    db.scalar.side_effect = [
        ctx.ownership,
        synthetic_execution_evidence(ctx.ownership, ctx.snapshot),
    ]
    db.scalars.return_value.all.return_value = ctx.reservations
    calls = []

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        side_effect=lambda *a, **k: (
            calls.append("authorize_and_lock") or (ctx.execution, ctx.source_id, ctx.installation, ctx.source)
        ),
    ) as authorize, patch(
        "app.services.data_quality_execution_protected_success."
        "validate_protected_workload",
        side_effect=lambda **k: calls.append("validate_protection"),
    ) as validate, patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
        side_effect=lambda *a, **k: calls.append("revalidate"),
    ) as revalidate, patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
        side_effect=lambda *a, **k: (
            calls.append("stage_outcome") or ctx.execution
        ),
    ) as stage:
        result = invoke(db, ctx)

    assert result is ctx.execution
    assert calls == [
        "authorize_and_lock",
        "validate_protection",
        "revalidate",
        "stage_outcome",
    ]
    authorize.assert_called_once()
    validate.assert_called_once()
    revalidate.assert_called_once_with(
        db,
        data_source_id=ctx.source_id,
        expected_host="approved.internal",
        expected_port=5432,
        expected_database="approved_db",
        expected_revision=7,
        expected_tls_binding=ctx.snapshot.tls_binding,
    )
    stage.assert_called_once_with(
        db,
        execution=ctx.execution,
        measurement=ctx.measurement,
        completed_at=ctx.completed_at,
    )
    db.commit.assert_not_called()
    db.add.assert_not_called()
    db.delete.assert_not_called()


@pytest.mark.parametrize(
    "state",
    ["unresolved", "released"],
)
def test_nonreserved_ownership_blocks_success(state):
    ctx = make_context()
    ctx.ownership.ownership_state = state
    db = Mock()
    db.scalar.side_effect = [
        ctx.ownership,
        synthetic_execution_evidence(ctx.ownership, ctx.snapshot),
    ]
    db.scalars.return_value.all.return_value = ctx.reservations

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        return_value=(ctx.execution, ctx.source_id, ctx.installation, ctx.source),
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "validate_protected_workload",
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
    ) as revalidate, patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
    ) as stage:
        with pytest.raises(ValueError):
            invoke(db, ctx)

    revalidate.assert_not_called()
    stage.assert_not_called()
    db.commit.assert_not_called()


def test_mismatched_source_blocks_revalidation_and_staging():
    ctx = make_context()
    ctx.ownership.data_source_id = uuid4()
    db = Mock()
    db.scalar.side_effect = [
        ctx.ownership,
        synthetic_execution_evidence(ctx.ownership, ctx.snapshot),
    ]
    db.scalars.return_value.all.return_value = ctx.reservations

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        return_value=(ctx.execution, ctx.source_id, ctx.installation, ctx.source),
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "validate_protected_workload",
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
    ) as revalidate, patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
    ) as stage:
        with pytest.raises(ValueError):
            invoke(db, ctx)

    revalidate.assert_not_called()
    stage.assert_not_called()


def test_connection_revalidation_failure_prevents_success():
    ctx = make_context()
    db = Mock()
    db.scalar.side_effect = [
        ctx.ownership,
        synthetic_execution_evidence(ctx.ownership, ctx.snapshot),
    ]
    db.scalars.return_value.all.return_value = ctx.reservations
    original_error = ValueError("Connection verification revoked")

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        return_value=(ctx.execution, ctx.source_id, ctx.installation, ctx.source),
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "validate_protected_workload",
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
        side_effect=original_error,
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
    ) as stage:
        with pytest.raises(ValueError) as captured:
            invoke(db, ctx)

    assert captured.value is original_error
    stage.assert_not_called()
    db.commit.assert_not_called()


def test_missing_ownership_prevents_revalidation_and_staging():
    ctx = make_context()
    db = Mock()
    db.scalar.return_value = None

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        return_value=(ctx.execution, ctx.source_id, ctx.installation, ctx.source),
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
    ) as revalidate, patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
    ) as stage:
        with pytest.raises(ValueError):
            invoke(db, ctx)

    revalidate.assert_not_called()
    stage.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "invalid_snapshot",
    [
        None,
        SimpleNamespace(config=None, connection_revision=7),
        SimpleNamespace(
            config=SimpleNamespace(
                host="", port=5432, database="approved_db"
            ),
            connection_revision=7,
        ),
        SimpleNamespace(
            config=SimpleNamespace(
                host="approved.internal",
                port=True,
                database="approved_db",
            ),
            connection_revision=7,
        ),
        SimpleNamespace(
            config=SimpleNamespace(
                host="approved.internal",
                port=5432,
                database="approved_db",
            ),
            connection_revision=-1,
        ),
    ],
)
def test_invalid_connection_snapshot_rejected_before_database_access(
    invalid_snapshot,
):
    ctx = make_context()
    ctx.snapshot = invalid_snapshot
    db = Mock()

    with pytest.raises(ValueError):
        invoke(db, ctx)

    db.scalar.assert_not_called()
    db.scalars.assert_not_called()
    db.query.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "reservation_state",
    ["unresolved", "released"],
)
def test_nonreserved_reservation_blocks_success(reservation_state):
    ctx = make_context()
    ctx.reservations[0].reservation_state = reservation_state

    db = Mock()
    db.scalar.side_effect = [
        ctx.ownership,
        synthetic_execution_evidence(ctx.ownership, ctx.snapshot),
    ]
    db.scalars.return_value.all.return_value = ctx.reservations

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        return_value=(ctx.execution, ctx.source_id, ctx.installation, ctx.source),
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "validate_protected_workload",
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
    ) as revalidate, patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
    ) as stage:
        with pytest.raises(ValueError):
            invoke(db, ctx)

    revalidate.assert_not_called()
    stage.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "field",
    ["execution_id", "project_id", "rule_id"],
)
def test_ownership_identity_mismatch_blocks_success(field):
    ctx = make_context()
    setattr(ctx.ownership, field, uuid4())

    db = Mock()
    db.scalar.side_effect = [
        ctx.ownership,
        synthetic_execution_evidence(ctx.ownership, ctx.snapshot),
    ]
    db.scalars.return_value.all.return_value = ctx.reservations

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        return_value=(ctx.execution, ctx.source_id, ctx.installation, ctx.source),
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
    ) as revalidate, patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
    ) as stage:
        with pytest.raises(ValueError):
            invoke(db, ctx)

    revalidate.assert_not_called()
    stage.assert_not_called()
    db.commit.assert_not_called()


def test_authorization_failure_blocks_protection_queries():
    ctx = make_context()
    db = Mock()
    denied = PermissionError("Execution authorization denied")

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        side_effect=denied,
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
    ) as revalidate, patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
    ) as stage:
        with pytest.raises(PermissionError) as captured:
            invoke(db, ctx)

    assert captured.value is denied
    db.scalar.assert_not_called()
    db.scalars.assert_not_called()
    revalidate.assert_not_called()
    stage.assert_not_called()
    db.commit.assert_not_called()

def test_protected_success_uses_coordinated_lock_before_workload_and_connection():
    """Capacity-first helper precedes ownership, connection, and staging."""
    ctx = make_context()
    events = []

    db = Mock()

    def load_ownership(*args, **kwargs):
        if "ownership" not in events:
            events.append("ownership")
            return ctx.ownership
        events.append("authorization_evidence")
        return synthetic_execution_evidence(
            ctx.ownership, ctx.snapshot
        )

    def load_reservations(*args, **kwargs):
        events.append("reservations")
        result = Mock()
        result.all.return_value = ctx.reservations
        return result

    db.scalar.side_effect = load_ownership
    db.scalars.side_effect = load_reservations

    with patch(
        "app.services.data_quality_execution_protected_success."
        "_lock_authorized_protected_start",
        side_effect=lambda *a, **k: (
            events.append("capacity_then_execution"),
            (ctx.execution, ctx.source_id, ctx.installation, ctx.source),
        )[1],
    ) as coordinated, patch(
        "app.services.data_quality_execution_protected_success."
        "validate_protected_workload",
        side_effect=lambda **k: events.append("validate_workload"),
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "revalidate_postgresql_execution_connection",
        side_effect=lambda *a, **k: events.append("connection"),
    ), patch(
        "app.services.data_quality_execution_protected_success."
        "stage_successful_execution_outcome",
        side_effect=lambda *a, **k: (
            events.append("stage_success"),
            ctx.execution,
        )[1],
    ):
        result = invoke(db, ctx)

    assert result is ctx.execution
    assert events == [
        "capacity_then_execution",
        "ownership",
        "reservations",
        "validate_workload",
        "authorization_evidence",
        "connection",
        "stage_success",
    ]

    coordinated.assert_called_once_with(
        db,
        project_id=ctx.project_id,
        execution_id=ctx.execution_id,
        actor_user_id=ctx.actor_user_id,
        expected_source_id=ctx.source_id,
    )

    db.commit.assert_not_called()
    db.delete.assert_not_called()


# Synthetic TLS evidence for offline authorization tests.
import pytest
from app.services.postgresql_tls_binding import PostgreSQLTLSBinding

TLS_DIGEST = "a" * 64
TLS_BINDING = PostgreSQLTLSBinding(
    ca_path="/synthetic/ca.pem",
    ca_sha256=TLS_DIGEST,
)


from app.services.postgresql_execution_authorization import (
    PostgreSQLExecutionConnectionSnapshot,
)

def synthetic_execution_evidence(
    ownership, snapshot
):
    from types import SimpleNamespace
    from datetime import datetime, timezone

    return SimpleNamespace(
        execution_id=ownership.execution_id,
        project_id=ownership.project_id,
        data_source_id=ownership.data_source_id,
        connection_revision=snapshot.connection_revision,
        authorized_host=snapshot.config.host,
        authorized_port=snapshot.config.port,
        authorized_database=snapshot.config.database,
        authorized_ip=snapshot.config.host_address,
        authorized_ca_sha256=snapshot.tls_binding.ca_sha256,
        authorized_at=datetime.now(timezone.utc),
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("missing", None),
        ("execution_id", None),
        ("project_id", None),
        ("data_source_id", None),
        ("connection_revision", 8),
        ("connection_revision", True),
        ("authorized_host", "wrong.invalid"),
        ("authorized_port", 5433),
        ("authorized_database", "wrong_database"),
        ("authorized_ip", "192.0.2.99"),
        ("authorized_ca_sha256", None),
        ("authorized_ca_sha256", "b" * 64),
        ("authorized_at", None),
        ("authorized_at", datetime(2026, 1, 1)),
    ],
)
def test_protected_success_rejects_mismatched_persisted_evidence(
    field, value
):
    ctx = make_context()
    evidence = synthetic_execution_evidence(
        ctx.ownership, ctx.snapshot
    )

    if field == "missing":
        evidence = None
    else:
        setattr(evidence, field, value)

    db = Mock()
    db.scalar.side_effect = [ctx.ownership, evidence]
    db.scalars.return_value.all.return_value = ctx.reservations

    module = (
        "app.services.data_quality_execution_protected_success."
    )

    with patch(
        module + "_lock_authorized_protected_start",
        return_value=(
            ctx.execution, ctx.source_id,
            ctx.installation, ctx.source
        ),
    ), patch(
        module + "validate_protected_workload",
    ), patch(
        module + "revalidate_postgresql_execution_connection",
    ) as revalidate, patch(
        module + "stage_successful_execution_outcome",
    ) as stage:
        with pytest.raises(
            ValueError, match="Persisted protected execution"
        ):
            invoke(db, ctx)

    revalidate.assert_not_called()
    stage.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()
    db.flush.assert_not_called()
    db.delete.assert_not_called()
