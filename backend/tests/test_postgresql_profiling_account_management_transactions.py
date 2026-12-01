"""Transaction safety contract for PostgreSQL account management.

These tests use synthetic ORM objects and mocked sessions.
Database atomicity is validated separately against PostgreSQL.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from pathlib import Path
import hashlib
from app.core.config import settings as tls_settings
from app.services.postgresql_tls_binding import PostgreSQLTLSBindingError, capture_postgresql_tls_binding

from app.models.client import Client
from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.models.postgresql_profiling_account_approval import (
    PostgreSQLProfilingAccountApprovalRecord,
)
from app.models.project import Project
from app.models.project_access import ProjectAccess
from app.models.user import User
from app.services import postgresql_profiling_account_management as service
from app.services.postgresql_profiling_account_management_authorization import (
    PostgreSQLProfilingAccountManagementError,
)


def audit_model():
    from app.models.postgresql_profiling_account_audit_event import (
        PostgreSQLProfilingAccountAuditEvent,
    )

    return PostgreSQLProfilingAccountAuditEvent


SECURITY_MODELS = (
    User,
    ProjectAccess,
    Project,
    DataSource,
    PostgreSQLConnectionIdentity,
    PostgreSQLProfilingAccountApprovalRecord,
)


PENDING_COLLECTIONS = (
    "new",
    "dirty",
    "deleted",
)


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


def invoke(ctx, operation):
    common = {
        "db": ctx.db,
        "actor_user_id": ctx.actor_id,
        "project_id": ctx.project_id,
        "data_source_id": ctx.source_id,
    }

    if operation == "create":
        configure_results(
            ctx,
            [ctx.source, ctx.identity, None],
        )

        return service.create_postgresql_profiling_account_approval(
            **common,
            expected_connection_revision=3,
            username="synthetic_readonly_account",
        )

    if operation == "revoke":
        configure_results(
            ctx,
            [ctx.source, ctx.identity, ctx.approval],
        )

        return service.revoke_postgresql_profiling_account_approval(
            **common,
            approval_id=ctx.approval_id,
        )

    raise AssertionError("Unexpected synthetic operation.")


def pending_snapshot(ctx):
    return {
        name: set(getattr(ctx.db, name))
        for name in PENDING_COLLECTIONS
    }


def assert_no_transaction_control(ctx):
    ctx.db.flush.assert_not_called()
    ctx.db.commit.assert_not_called()
    ctx.db.rollback.assert_not_called()
    ctx.db.begin.assert_not_called()
    ctx.db.begin_nested.assert_not_called()
    ctx.db.delete.assert_not_called()


def assert_pending_denied(ctx, operation):
    before = pending_snapshot(ctx)
    original_approval = vars(ctx.approval).copy()

    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        invoke(ctx, operation)

    assert pending_snapshot(ctx) == before
    assert vars(ctx.approval) == original_approval

    ctx.authority.assert_not_called()
    ctx.db.execute.assert_not_called()
    ctx.db.scalar.assert_not_called()
    ctx.db.add.assert_not_called()
    ctx.db.add_all.assert_not_called()

    assert_no_transaction_control(ctx)


@pytest.mark.parametrize("operation", ["create", "revoke"])
@pytest.mark.parametrize("collection", PENDING_COLLECTIONS)
@pytest.mark.parametrize(
    "model",
    SECURITY_MODELS,
    ids=lambda model: model.__name__,
)
def test_pending_security_metadata_is_denied(
    context,
    operation,
    collection,
    model,
):
    pending = model()

    getattr(context.db, collection).add(pending)

    assert_pending_denied(context, operation)


@pytest.mark.parametrize("operation", ["create", "revoke"])
@pytest.mark.parametrize("collection", PENDING_COLLECTIONS)
def test_pending_audit_metadata_is_denied(
    context,
    operation,
    collection,
):
    pending = audit_model()()

    getattr(context.db, collection).add(pending)

    assert_pending_denied(context, operation)


@pytest.mark.parametrize("operation", ["create", "revoke"])
@pytest.mark.parametrize("collection", PENDING_COLLECTIONS)
def test_unrelated_pending_metadata_is_preserved(
    context,
    operation,
    collection,
):
    pending = Client(
        id=uuid4(),
        name="Synthetic unrelated client",
    )

    getattr(context.db, collection).add(pending)

    before = pending_snapshot(context)

    result = invoke(context, operation)

    assert result is not None
    assert pending_snapshot(context) == before
    assert pending.name == "Synthetic unrelated client"

    context.authority.assert_called_once()
    assert_no_transaction_control(context)


def test_duplicate_pending_approval_is_denied(context):
    pending = PostgreSQLProfilingAccountApprovalRecord(
        id=uuid4(),
        data_source_id=context.source_id,
        connection_revision=3,
        username="synthetic_readonly_account",
        approved_by_user_id=context.actor_id,
        revoked_at=None,
        revoked_by_user_id=None,
    )

    context.db.new.add(pending)

    assert_pending_denied(context, "create")

    assert pending in context.db.new
    assert pending.revoked_at is None
    assert pending.revoked_by_user_id is None


@pytest.mark.parametrize("operation", ["create", "revoke"])
def test_unflushed_revocation_is_not_overwritten(
    context,
    operation,
):
    revoked_at = datetime.now(timezone.utc)

    pending = PostgreSQLProfilingAccountApprovalRecord(
        id=context.approval_id,
        data_source_id=context.source_id,
        connection_revision=3,
        username=context.approval.username,
        approved_by_user_id=context.approval.approved_by_user_id,
        approved_at=context.approval.approved_at,
        revoked_at=revoked_at,
        revoked_by_user_id=context.actor_id,
    )

    context.db.dirty.add(pending)

    assert_pending_denied(context, operation)

    assert pending.revoked_at == revoked_at
    assert pending.revoked_by_user_id == context.actor_id


@pytest.mark.parametrize("operation", ["create", "revoke"])
def test_pending_permission_grant_cannot_authorize(
    context,
    operation,
):
    pending = ProjectAccess(
        user_id=context.actor_id,
        project_id=context.project_id,
        can_manage_postgresql_profiling_accounts=True,
    )

    context.db.new.add(pending)

    assert_pending_denied(context, operation)


@pytest.mark.parametrize("operation", ["create", "revoke"])
def test_pending_permission_removal_is_not_discarded(
    context,
    operation,
):
    pending = ProjectAccess(
        user_id=context.actor_id,
        project_id=context.project_id,
        can_manage_postgresql_profiling_accounts=False,
    )

    context.db.dirty.add(pending)

    assert_pending_denied(context, operation)

    assert pending.can_manage_postgresql_profiling_accounts is False


@pytest.mark.parametrize("operation", ["create", "revoke"])
def test_pending_connection_revision_is_not_discarded(
    context,
    operation,
):
    pending = PostgreSQLConnectionIdentity(
        data_source_id=context.source_id,
        connection_revision=4,
        is_verified=False,
        verified_at=None,
    )

    context.db.dirty.add(pending)

    assert_pending_denied(context, operation)

    assert pending.connection_revision == 4
    assert pending.is_verified is False


@pytest.mark.parametrize("operation", ["create", "revoke"])
def test_pending_denial_does_not_disclose_identifiers(
    context,
    operation,
):
    pending = PostgreSQLProfilingAccountApprovalRecord(
        id=context.approval_id,
        data_source_id=context.source_id,
        connection_revision=3,
        username="synthetic_sensitive_account",
        approved_by_user_id=context.actor_id,
    )

    context.db.new.add(pending)

    with pytest.raises(
        PostgreSQLProfilingAccountManagementError
    ) as error:
        invoke(context, operation)

    message = str(error.value)

    assert pending.username not in message

    for identifier in (
        context.actor_id,
        context.project_id,
        context.source_id,
        context.approval_id,
    ):
        assert str(identifier) not in message


@pytest.mark.parametrize("operation", ["create", "revoke"])
def test_clean_session_preserves_transaction_ownership(
    context,
    operation,
):
    result = invoke(context, operation)

    assert result is not None
    context.authority.assert_called_once()

    assert_no_transaction_control(context)

@pytest.fixture
def compatibility_tls(tmp_path, monkeypatch):
    ca = tmp_path / "compatibility-ca.pem"
    ca.write_bytes(b"synthetic compatibility CA")
    monkeypatch.setattr(tls_settings, "postgresql_verification_ssl_root_cert", str(ca))
    return capture_postgresql_tls_binding(settings=tls_settings)
