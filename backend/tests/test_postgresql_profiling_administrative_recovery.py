"""Offline administrative recovery boundary tests."""

from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
import json

import pytest
from pydantic import SecretStr

from app.services import (
    postgresql_profiling_administrative_recovery as recovery,
)


@pytest.fixture
def ctx():
    now = datetime.now(timezone.utc)

    workload = SimpleNamespace(
        id=uuid4(),
        project_id=uuid4(),
        data_source_id=uuid4(),
        ownership_state="reserved",
        created_at=now - timedelta(minutes=5),
        released_at=None,
        release_reason=None,
        release_evidence_reference=None,
    )

    evidence = SimpleNamespace(
        workload_id=workload.id,
        recorded_at=now - timedelta(minutes=2),
        connection_revision=1,
        source_host="synthetic-db",
        source_port=5432,
        source_database="synthetic",
        source_username="reader",
        source_ip="192.0.2.10",
        ca_sha256="a" * 64,
        backend_pid=123,
        backend_started_at=now - timedelta(minutes=3),
        server_started_at=now - timedelta(days=1),
        server_system_identifier="123456789",
    )

    snapshot = SimpleNamespace(
        connection_revision=1,
        tls_binding=SimpleNamespace(ca_sha256="a" * 64),
        config=SimpleNamespace(
            host="synthetic-db",
            port=5432,
            database="synthetic",
            username="reader",
            host_address="192.0.2.10",
        ),
    )

    return SimpleNamespace(
        workload=workload,
        evidence=evidence,
        snapshot=snapshot,
        actor_id=uuid4(),
        grant_id=uuid4(),
        db=Mock(),
        now=now,
    )


def active(ctx):
    recovery._require_active_workload(
        ctx.workload,
        workload_id=ctx.workload.id,
        project_id=ctx.workload.project_id,
        data_source_id=ctx.workload.data_source_id,
    )


def test_reserved_workload_eligible(ctx):
    active(ctx)


def test_unresolved_workload_eligible(ctx):
    ctx.workload.ownership_state = "unresolved"
    active(ctx)


def test_released_workload_denied(ctx):
    ctx.workload.ownership_state = "released"

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        active(ctx)


def test_missing_evidence_denied(ctx):
    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recovery._require_evidence_matches(
            None, ctx.workload, ctx.snapshot
        )


def test_matching_evidence_accepted(ctx):
    recovery._require_evidence_matches(
        ctx.evidence, ctx.workload, ctx.snapshot
    )


@pytest.mark.parametrize(
    "name,value",
    [
        ("workload_id", uuid4()),
        ("connection_revision", 2),
        ("source_host", "other-db"),
        ("source_port", 5433),
        ("source_database", "other"),
        ("source_username", "other"),
        ("source_ip", "192.0.2.11"),
        ("ca_sha256", "b" * 64),
    ],
)
def test_mismatched_evidence_denied(ctx, name, value):
    setattr(ctx.evidence, name, value)

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recovery._require_evidence_matches(
            ctx.evidence, ctx.workload, ctx.snapshot
        )


def test_old_evidence_denied(ctx):
    ctx.evidence.recorded_at = (
        ctx.workload.created_at - timedelta(seconds=1)
    )

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recovery._require_evidence_matches(
            ctx.evidence, ctx.workload, ctx.snapshot
        )


def observed(ctx):
    return dict(
        server_system_identifier=(
            ctx.evidence.server_system_identifier
        ),
        server_started_at=ctx.evidence.server_started_at,
        backend_pid=456,
    )


def test_same_server_accepted(ctx):
    recovery._require_same_server(
        ctx.evidence, observed(ctx)
    )


@pytest.mark.parametrize(
    "name,value",
    [
        ("server_system_identifier", "987654321"),
        ("server_started_at", datetime.now(timezone.utc)),
        ("backend_pid", 123),
    ],
)
def test_wrong_server_or_same_session_denied(ctx, name, value):
    identity = observed(ctx)
    identity[name] = value

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recovery._require_same_server(
            ctx.evidence, identity
        )


def release(ctx, verified_at):
    return recovery._release_verified_workload(
        db=ctx.db,
        workload=ctx.workload,
        actor_id=ctx.actor_id,
        grant_id=ctx.grant_id,
        evidence=ctx.evidence,
        verified_at=verified_at,
    )


def test_release_contains_structured_audit(ctx):
    assert release(ctx, ctx.now) == ctx.workload.id

    assert ctx.workload.ownership_state == "released"
    assert ctx.workload.released_at is not None

    audit = json.loads(
        ctx.workload.release_evidence_reference
    )

    assert audit["actor_id"] == str(ctx.actor_id)
    assert audit["resolution_grant_id"] == str(ctx.grant_id)
    assert audit["workload_id"] == str(ctx.workload.id)
    assert audit["backend_pid"] == 123
    assert audit["type"] == "verified_source_termination"

    ctx.db.flush.assert_called_once()
    ctx.db.commit.assert_not_called()


def test_duplicate_release_denied(ctx):
    release(ctx, ctx.now)

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        release(ctx, ctx.now)


def test_stale_verification_denied(ctx):
    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        release(
            ctx,
            ctx.evidence.recorded_at - timedelta(seconds=1),
        )

    assert ctx.workload.ownership_state == "reserved"
    ctx.db.flush.assert_not_called()


def test_future_verification_denied(ctx):
    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        release(ctx, ctx.now + timedelta(days=1))

    assert ctx.workload.ownership_state == "reserved"


@pytest.mark.parametrize(
    "admin,active,revoked",
    [
        (False, True, False),
        (True, False, False),
        (True, True, True),
    ],
)
def test_invalid_admin_authority_denied(
    ctx, monkeypatch, admin, active, revoked
):
    monkeypatch.setattr(
        recovery,
        "_require_session_authority",
        Mock(return_value=ctx.workload.project_id),
    )

    monkeypatch.setattr(
        recovery,
        "_locked",
        Mock(return_value=SimpleNamespace(
            is_active=active,
            is_installation_admin=admin,
        )),
    )

    ctx.db.scalar.return_value = SimpleNamespace(
        id=ctx.grant_id,
        user_id=ctx.actor_id,
        project_id=ctx.workload.project_id,
        revoked_at=ctx.now if revoked else None,
    )

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recovery._require_admin(
            db=ctx.db,
            user_id=ctx.actor_id,
            data_source_id=ctx.workload.data_source_id,
            session_token=SecretStr("synthetic"),
        )


def test_public_failure_sanitized(ctx, monkeypatch):
    monkeypatch.setattr(
        recovery,
        "require_postgresql_profiling_execution_enabled",
        Mock(),
    )

    transaction = Mock(
        side_effect=RuntimeError("synthetic secret detail")
    )

    monkeypatch.setattr(
        recovery,
        "_run_measurement_transaction",
        transaction,
    )

    with pytest.raises(
        recovery.PostgreSQLProfilingRecoveryError
    ) as exc:
        recovery.recover_postgresql_profiling_workload(
            workload_id=ctx.workload.id,
            data_source_id=ctx.workload.data_source_id,
            user_id=ctx.actor_id,
            session_token=SecretStr("synthetic"),
            password=SecretStr("synthetic"),
        )

    assert "secret detail" not in str(exc.value)
    transaction.assert_called_once()


def test_invalid_credentials_prevent_transaction(
    ctx, monkeypatch
):
    monkeypatch.setattr(
        recovery,
        "require_postgresql_profiling_execution_enabled",
        Mock(),
    )

    transaction = Mock()

    monkeypatch.setattr(
        recovery,
        "_run_measurement_transaction",
        transaction,
    )

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recovery.recover_postgresql_profiling_workload(
            workload_id=ctx.workload.id,
            data_source_id=ctx.workload.data_source_id,
            user_id=ctx.actor_id,
            session_token=SecretStr("synthetic"),
            password=SecretStr(""),
        )

    transaction.assert_not_called()


def test_termination_query_is_read_only():
    query = recovery.TERMINATION_QUERY.lower()

    assert "select not exists" in query
    assert "pg_catalog.pg_stat_activity" in query
    assert "where pid = %s" in query
    assert "pg_terminate_backend" not in query
    assert "pg_cancel_backend" not in query
