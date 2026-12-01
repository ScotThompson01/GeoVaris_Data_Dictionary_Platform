"""Security contract for PostgreSQL profiling account lifecycle audits."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from pathlib import Path
import hashlib
from app.core.config import settings as tls_settings
from app.services.postgresql_tls_binding import PostgreSQLTLSBindingError, capture_postgresql_tls_binding
from sqlalchemy import CheckConstraint, ForeignKeyConstraint
from sqlalchemy import UniqueConstraint

from app.core.config import settings
from app.models.postgresql_profiling_account_approval import (
    PostgreSQLProfilingAccountApprovalRecord,
)
from app.services import postgresql_profiling_account_management as service
from app.services.postgresql_profiling_account_management_authorization import (
    PostgreSQLProfilingAccountManagementError,
)


def audit_model():
    from app.models.postgresql_profiling_account_audit_event import (
        PostgreSQLProfilingAccountAuditEvent,
    )

    return PostgreSQLProfilingAccountAuditEvent


@pytest.fixture
def context(monkeypatch, compatibility_tls):
    actor_id = uuid4()
    project_id = uuid4()
    source_id = uuid4()
    approval_id = uuid4()
    approved_at = datetime.now(timezone.utc) - timedelta(days=1)

    source = SimpleNamespace(
        id=source_id,
        project_id=project_id,
        source_type="postgresql",
        connection_mode="database",
        is_active=True,
    )

    identity = SimpleNamespace(
        data_source_id=source_id,
        connection_revision=3,
        is_verified=True,
        verified_ca_sha256=compatibility_tls.ca_sha256,
        verified_at=approved_at,
    )

    approval = SimpleNamespace(
        id=approval_id,
        data_source_id=source_id,
        connection_revision=3,
        username="synthetic_readonly_account",
        approved_by_user_id=uuid4(),
        approved_at=approved_at,
        revoked_at=None,
        revoked_by_user_id=None,
    )

    db = MagicMock()
    db.new = set()
    db.dirty = set()
    db.deleted = set()

    authority = MagicMock()

    monkeypatch.setattr(
        service,
        "require_account_management_authority",
        authority,
    )

    return SimpleNamespace(
        db=db,
        authority=authority,
        actor_id=actor_id,
        project_id=project_id,
        source_id=source_id,
        approval_id=approval_id,
        source=source,
        identity=identity,
        approval=approval,
    )


def configure_results(ctx, records):
    results = []

    for record in records:
        result = MagicMock()
        result.scalar_one_or_none.return_value = record
        results.append(result)

    ctx.db.execute.side_effect = results


def create(ctx, existing=None):
    configure_results(
        ctx,
        [ctx.source, ctx.identity, existing],
    )

    return service.create_postgresql_profiling_account_approval(
        db=ctx.db,
        actor_user_id=ctx.actor_id,
        project_id=ctx.project_id,
        data_source_id=ctx.source_id,
        expected_connection_revision=3,
        username="synthetic_readonly_account",
    )


def revoke(ctx):
    configure_results(
        ctx,
        [ctx.source, ctx.identity, ctx.approval],
    )

    return service.revoke_postgresql_profiling_account_approval(
        db=ctx.db,
        actor_user_id=ctx.actor_id,
        project_id=ctx.project_id,
        data_source_id=ctx.source_id,
        approval_id=ctx.approval_id,
    )


def staged_objects(ctx):
    objects = [
        call.args[0]
        for call in ctx.db.add.call_args_list
    ]

    for call in ctx.db.add_all.call_args_list:
        objects.extend(call.args[0])

    return objects


def single_audit(ctx):
    model = audit_model()

    events = [
        obj
        for obj in staged_objects(ctx)
        if isinstance(obj, model)
    ]

    assert len(events) == 1
    return events[0]


def assert_no_transaction_control(ctx):
    ctx.db.flush.assert_not_called()
    ctx.db.commit.assert_not_called()
    ctx.db.rollback.assert_not_called()
    ctx.db.begin.assert_not_called()
    ctx.db.begin_nested.assert_not_called()
    ctx.db.delete.assert_not_called()


def assert_audit_scope(event, ctx, approval_id, event_type):
    assert isinstance(event.id, UUID)
    assert event.project_id == ctx.project_id
    assert event.actor_user_id == ctx.actor_id
    assert event.approval_id == approval_id
    assert event.event_type == event_type


def test_audit_model_has_exact_nonsecret_columns():
    table = audit_model().__table__

    assert table.name == "postgresql_profiling_account_audit_events"

    assert set(table.columns.keys()) == {
        "id",
        "project_id",
        "actor_user_id",
        "approval_id",
        "event_type",
        "created_at",
    }


def test_audit_columns_are_required():
    table = audit_model().__table__

    assert all(
        column.nullable is False
        for column in table.columns
    )


def test_audit_primary_key_is_uuid():
    table = audit_model().__table__

    assert list(table.primary_key.columns.keys()) == ["id"]
    assert table.c.id.type.python_type is UUID


def test_audit_foreign_keys_are_restrictive():
    table = audit_model().__table__

    foreign_keys = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    ]

    targets = {
        element.target_fullname
        for constraint in foreign_keys
        for element in constraint.elements
    }

    assert targets == {
        "projects.id",
        "users.id",
        "postgresql_profiling_account_approvals.id",
    }

    assert all(
        constraint.ondelete == "RESTRICT"
        for constraint in foreign_keys
    )


def test_audit_event_types_are_constrained():
    table = audit_model().__table__

    checks = [
        str(constraint.sqltext)
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    ]

    assert any(
        "event_type" in check
        and "account.approved" in check
        and "account.revoked" in check
        for check in checks
    )


def test_audit_lifecycle_event_is_unique():
    table = audit_model().__table__

    assert any(
        isinstance(constraint, UniqueConstraint)
        and set(constraint.columns.keys())
        == {"approval_id", "event_type"}
        for constraint in table.constraints
    )


def test_audit_timestamp_has_server_default():
    column = audit_model().__table__.c.created_at

    assert column.type.timezone is True
    assert column.server_default is not None


def test_audit_model_is_registered():
    from app.db import base
    from app import models
    from app.db.session import Base

    model = audit_model()

    assert base.PostgreSQLProfilingAccountAuditEvent is model
    assert models.PostgreSQLProfilingAccountAuditEvent is model

    assert model.__tablename__ in Base.metadata.tables

    assert "PostgreSQLProfilingAccountAuditEvent" in base.__all__
    assert "PostgreSQLProfilingAccountAuditEvent" in models.__all__


def test_creation_stages_exactly_one_approval_and_audit(context):
    record = create(context)
    objects = staged_objects(context)

    assert isinstance(
        record,
        PostgreSQLProfilingAccountApprovalRecord,
    )

    assert len(objects) == 2
    assert any(obj is record for obj in objects)

    single_audit(context)


def test_creation_audit_has_correct_scope(context):
    record = create(context)
    event = single_audit(context)

    assert_audit_scope(
        event,
        context,
        record.id,
        "account.approved",
    )


def test_creation_audit_timestamp_is_not_caller_supplied(context):
    create(context)
    event = single_audit(context)

    assert event.created_at is None


def test_revocation_stages_exactly_one_audit(context):
    result = revoke(context)

    assert result is context.approval
    assert len(staged_objects(context)) == 1

    single_audit(context)


def test_revocation_audit_has_correct_scope(context):
    revoke(context)
    event = single_audit(context)

    assert_audit_scope(
        event,
        context,
        context.approval_id,
        "account.revoked",
    )


def test_revocation_audit_preserves_original_history(context):
    original = vars(context.approval).copy()

    result = revoke(context)
    event = single_audit(context)

    for key, value in original.items():
        if key not in {"revoked_at", "revoked_by_user_id"}:
            assert getattr(result, key) == value

    assert result.revoked_by_user_id == context.actor_id
    assert result.revoked_at is not None
    assert event.created_at is None


def test_unauthorized_creation_stages_nothing(context):
    context.authority.side_effect = (
        PostgreSQLProfilingAccountManagementError("Denied.")
    )

    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        create(context)

    assert staged_objects(context) == []
    context.db.execute.assert_not_called()
    assert_no_transaction_control(context)


def test_unauthorized_revocation_stages_nothing(context):
    original = vars(context.approval).copy()

    context.authority.side_effect = (
        PostgreSQLProfilingAccountManagementError("Denied.")
    )

    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        revoke(context)

    assert staged_objects(context) == []
    assert vars(context.approval) == original
    context.db.execute.assert_not_called()
    assert_no_transaction_control(context)


def test_duplicate_creation_stages_no_audit(context):
    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        create(context, existing=context.approval)

    assert staged_objects(context) == []
    assert_no_transaction_control(context)


def test_repeated_revocation_stages_no_audit(context):
    context.approval.revoked_at = datetime.now(timezone.utc)
    context.approval.revoked_by_user_id = uuid4()

    original = vars(context.approval).copy()

    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        revoke(context)

    assert staged_objects(context) == []
    assert vars(context.approval) == original
    assert_no_transaction_control(context)


def test_creation_audit_preserves_caller_transaction(context):
    create(context)
    single_audit(context)

    assert_no_transaction_control(context)


def test_revocation_audit_preserves_caller_transaction(context):
    revoke(context)
    single_audit(context)

    assert_no_transaction_control(context)


def test_creation_audit_does_not_enable_execution(context):
    assert settings.postgresql_profiling_execution_enabled is False
    assert settings.dq_execution_admission_enabled is False

    create(context)
    single_audit(context)

    assert settings.postgresql_profiling_execution_enabled is False
    assert settings.dq_execution_admission_enabled is False


def test_revocation_audit_does_not_enable_execution(context):
    assert settings.postgresql_profiling_execution_enabled is False
    assert settings.dq_execution_admission_enabled is False

    revoke(context)
    single_audit(context)

    assert settings.postgresql_profiling_execution_enabled is False
    assert settings.dq_execution_admission_enabled is False

@pytest.fixture
def compatibility_tls(tmp_path, monkeypatch):
    ca = tmp_path / "compatibility-ca.pem"
    ca.write_bytes(b"synthetic compatibility CA")
    monkeypatch.setattr(tls_settings, "postgresql_verification_ssl_root_cert", str(ca))
    return capture_postgresql_tls_binding(settings=tls_settings)
