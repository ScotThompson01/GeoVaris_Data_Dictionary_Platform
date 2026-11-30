"""Security contract for trusted PostgreSQL account revocation."""

import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound

from app.core.config import settings
from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.models.postgresql_profiling_account_approval import (
    PostgreSQLProfilingAccountApprovalRecord,
)
from app.services import postgresql_profiling_account_management
from app.services.postgresql_profiling_account_management_authorization import (
    PostgreSQLProfilingAccountManagementError,
)


INVALID_IDENTITIES = (
    None,
    "",
    "not-a-uuid",
    1,
    True,
    object(),
)


@pytest.fixture
def context(monkeypatch):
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
        verified_at=approved_at,
    )

    approval = SimpleNamespace(
        id=approval_id,
        data_source_id=source_id,
        connection_revision=3,
        username="ReadOnly_User",
        approved_by_user_id=uuid4(),
        approved_at=approved_at,
        revoked_at=None,
        revoked_by_user_id=None,
    )

    authority = MagicMock()

    monkeypatch.setattr(
        postgresql_profiling_account_management,
        "require_account_management_authority",
        authority,
    )

    db = MagicMock()

    ctx = SimpleNamespace(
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

    configure_results(ctx)

    return ctx


def configure_results(ctx):
    results = []

    for record in (
        ctx.source,
        ctx.identity,
        ctx.approval,
    ):
        result = MagicMock()
        result.scalar_one_or_none.return_value = record
        results.append(result)

    ctx.db.execute.side_effect = results


def revoke(ctx, **overrides):
    arguments = {
        "db": ctx.db,
        "actor_user_id": ctx.actor_id,
        "project_id": ctx.project_id,
        "data_source_id": ctx.source_id,
        "approval_id": ctx.approval_id,
    }

    arguments.update(overrides)

    return (
        postgresql_profiling_account_management
        .revoke_postgresql_profiling_account_approval(
            **arguments
        )
    )


def assert_no_transaction_mutation(ctx):
    ctx.db.add.assert_not_called()
    ctx.db.add_all.assert_not_called()
    ctx.db.delete.assert_not_called()
    ctx.db.flush.assert_not_called()
    ctx.db.commit.assert_not_called()
    ctx.db.rollback.assert_not_called()
    ctx.db.begin.assert_not_called()
    ctx.db.begin_nested.assert_not_called()


def assert_denied(ctx, **overrides):
    original = vars(ctx.approval).copy()

    with pytest.raises(
        PostgreSQLProfilingAccountManagementError
    ):
        revoke(ctx, **overrides)

    assert vars(ctx.approval) == original
    assert_no_transaction_mutation(ctx)


@pytest.mark.parametrize("value", INVALID_IDENTITIES)
def test_invalid_actor_identity_is_denied(context, value):
    assert_denied(context, actor_user_id=value)
    context.authority.assert_not_called()
    context.db.execute.assert_not_called()


@pytest.mark.parametrize("value", INVALID_IDENTITIES)
def test_invalid_project_identity_is_denied(context, value):
    assert_denied(context, project_id=value)
    context.authority.assert_not_called()
    context.db.execute.assert_not_called()


@pytest.mark.parametrize("value", INVALID_IDENTITIES)
def test_invalid_source_identity_is_denied(context, value):
    assert_denied(context, data_source_id=value)
    context.authority.assert_not_called()
    context.db.execute.assert_not_called()


@pytest.mark.parametrize("value", INVALID_IDENTITIES)
def test_invalid_approval_identity_is_denied(context, value):
    assert_denied(context, approval_id=value)
    context.authority.assert_not_called()
    context.db.execute.assert_not_called()


def test_missing_authority_prevents_source_lookup(context):
    context.authority.side_effect = (
        PostgreSQLProfilingAccountManagementError(
            "Permission required."
        )
    )

    assert_denied(context)

    context.db.execute.assert_not_called()


def test_missing_source_is_denied(context):
    context.source = None
    configure_results(context)

    assert_denied(context)

    assert context.db.execute.call_count == 1


def test_mismatched_source_identity_is_denied(context):
    context.source.id = uuid4()

    assert_denied(context)

    assert context.db.execute.call_count == 1


def test_cross_project_source_is_denied(context):
    context.source.project_id = uuid4()

    assert_denied(context)

    assert context.db.execute.call_count == 1


def test_missing_connection_identity_is_denied(context):
    context.identity = None
    configure_results(context)

    assert_denied(context)

    assert context.db.execute.call_count == 2


def test_mismatched_connection_identity_is_denied(context):
    context.identity.data_source_id = uuid4()

    assert_denied(context)

    assert context.db.execute.call_count == 2


def test_missing_approval_is_denied(context):
    result = MagicMock()
    result.scalar_one_or_none.return_value = None

    source_result = MagicMock()
    source_result.scalar_one_or_none.return_value = (
        context.source
    )

    identity_result = MagicMock()
    identity_result.scalar_one_or_none.return_value = (
        context.identity
    )

    context.db.execute.side_effect = [
        source_result,
        identity_result,
        result,
    ]

    assert_denied(context)


def test_mismatched_approval_identity_is_denied(context):
    context.approval.id = uuid4()

    assert_denied(context)


def test_cross_source_approval_is_denied(context):
    context.approval.data_source_id = uuid4()

    assert_denied(context)


@pytest.mark.parametrize(
    "value",
    (None, 0, -1, True, "3", 2147483648),
)
def test_invalid_approval_revision_is_denied(
    context,
    value,
):
    context.approval.connection_revision = value

    assert_denied(context)


@pytest.mark.parametrize(
    "value",
    (None, "", " ", "\x00", "x" * 64),
)
def test_invalid_persisted_username_is_denied(
    context,
    value,
):
    context.approval.username = value

    assert_denied(context)


@pytest.mark.parametrize("value", INVALID_IDENTITIES)
def test_invalid_original_approver_is_denied(
    context,
    value,
):
    context.approval.approved_by_user_id = value

    assert_denied(context)


@pytest.mark.parametrize(
    "value",
    (
        None,
        "2026-01-01",
        datetime(2026, 1, 1),
    ),
)
def test_invalid_approval_timestamp_is_denied(
    context,
    value,
):
    context.approval.approved_at = value

    assert_denied(context)


def test_future_approval_timestamp_is_denied(context):
    context.approval.approved_at = (
        datetime.now(timezone.utc) + timedelta(days=1)
    )

    assert_denied(context)


def test_already_revoked_approval_is_denied(context):
    context.approval.revoked_at = (
        datetime.now(timezone.utc)
    )
    context.approval.revoked_by_user_id = uuid4()

    assert_denied(context)


def test_partial_revocation_timestamp_is_denied(context):
    context.approval.revoked_at = (
        datetime.now(timezone.utc)
    )

    assert_denied(context)


def test_partial_revocation_actor_is_denied(context):
    context.approval.revoked_by_user_id = uuid4()

    assert_denied(context)


@pytest.mark.parametrize("query_index", (0, 1, 2))
def test_ambiguous_metadata_is_denied(
    context,
    query_index,
):
    results = []

    for index, record in enumerate(
        (
            context.source,
            context.identity,
            context.approval,
        )
    ):
        result = MagicMock()

        if index == query_index:
            result.scalar_one_or_none.side_effect = (
                MultipleResultsFound("synthetic detail")
            )
        else:
            result.scalar_one_or_none.return_value = (
                record
            )

        results.append(result)

    context.db.execute.side_effect = results

    assert_denied(context)


def test_authority_precedes_source_lookup(context):
    events = []

    context.authority.side_effect = (
        lambda **kwargs: events.append("authority")
    )

    records = iter(
        (
            context.source,
            context.identity,
            context.approval,
        )
    )

    def execute(statement):
        events.append("query")
        result = MagicMock()
        result.scalar_one_or_none.return_value = (
            next(records)
        )
        return result

    context.db.execute.side_effect = execute

    revoke(context)

    assert events == [
        "authority",
        "query",
        "query",
        "query",
    ]

    context.authority.assert_called_once_with(
        db=context.db,
        actor_user_id=context.actor_id,
        project_id=context.project_id,
    )


def test_source_identity_and_approval_are_locked(context):
    revoke(context)

    expected = (
        select(DataSource).where(
            DataSource.id == context.source_id,
            DataSource.project_id == context.project_id,
        ),
        select(PostgreSQLConnectionIdentity).where(
            PostgreSQLConnectionIdentity.data_source_id
            == context.source_id,
        ),
        select(PostgreSQLProfilingAccountApprovalRecord)
        .where(
            PostgreSQLProfilingAccountApprovalRecord.id
            == context.approval_id,
            PostgreSQLProfilingAccountApprovalRecord
            .data_source_id == context.source_id,
        ),
    )

    calls = context.db.execute.call_args_list

    assert len(calls) == 3

    for call, statement in zip(calls, expected):
        actual = call.args[0]

        assert actual.compare(
            statement.with_for_update()
        )

        options = actual.get_execution_options()

        assert options["populate_existing"] is True
        assert options["autoflush"] is False


def test_inactive_source_can_be_revoked(context):
    context.source.is_active = False

    assert revoke(context) is context.approval


def test_unverified_connection_can_be_revoked(context):
    context.identity.is_verified = False
    context.identity.verified_at = None

    assert revoke(context) is context.approval


def test_historical_revision_can_be_revoked(context):
    context.identity.connection_revision = 4

    assert revoke(context) is context.approval

    assert context.approval.connection_revision == 3


def test_changed_source_type_does_not_prevent_revocation(
    context,
):
    context.source.source_type = "csv"

    assert revoke(context) is context.approval


def test_changed_connection_mode_does_not_prevent_revocation(
    context,
):
    context.source.connection_mode = "file"

    assert revoke(context) is context.approval


def test_success_preserves_original_approval_history(
    context,
):
    original = vars(context.approval).copy()

    result = revoke(context)

    assert result is context.approval

    for key, value in original.items():
        if key not in (
            "revoked_at",
            "revoked_by_user_id",
        ):
            assert getattr(result, key) == value

    assert result.revoked_by_user_id == context.actor_id
    assert result.revoked_at is not None


def test_revocation_timestamp_is_internally_generated(
    context,
):
    before = datetime.now(timezone.utc)

    result = revoke(context)

    after = datetime.now(timezone.utc)

    assert isinstance(result.revoked_at, datetime)
    assert result.revoked_at.utcoffset() == timedelta(0)
    assert before <= result.revoked_at <= after
    assert result.revoked_at >= result.approved_at


def test_revocation_preserves_caller_transaction(context):
    from app.models.postgresql_profiling_account_audit_event import (
        PostgreSQLProfilingAccountAuditEvent,
    )

    result = revoke(context)

    assert result is context.approval

    context.db.add.assert_called_once()

    event = context.db.add.call_args.args[0]

    assert isinstance(
        event,
        PostgreSQLProfilingAccountAuditEvent,
    )

    assert event.project_id == context.project_id
    assert event.actor_user_id == context.actor_id
    assert event.approval_id == context.approval_id
    assert event.event_type == "account.revoked"
    assert event.created_at is None

    context.db.add_all.assert_not_called()
    context.db.delete.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()
    context.db.begin.assert_not_called()
    context.db.begin_nested.assert_not_called()


def test_revocation_accepts_no_credentials_or_timestamps(
    context,
):
    function = (
        postgresql_profiling_account_management
        .revoke_postgresql_profiling_account_approval
    )

    signature = inspect.signature(function)

    assert tuple(signature.parameters) == (
        "db",
        "actor_user_id",
        "project_id",
        "data_source_id",
        "approval_id",
    )

    assert all(
        parameter.kind
        == inspect.Parameter.KEYWORD_ONLY
        for parameter in signature.parameters.values()
    )


def test_revocation_denial_does_not_expose_identifiers(
    context,
):
    context.approval.data_source_id = uuid4()

    with pytest.raises(
        PostgreSQLProfilingAccountManagementError
    ) as error:
        revoke(context)

    message = str(error.value)

    for identifier in (
        context.actor_id,
        context.project_id,
        context.source_id,
        context.approval_id,
        context.approval.data_source_id,
    ):
        assert str(identifier) not in message

    assert context.approval.username not in message


def test_revocation_does_not_enable_profiling(
    context,
    monkeypatch,
):
    monkeypatch.setattr(
        settings,
        "postgresql_profiling_execution_enabled",
        False,
    )

    monkeypatch.setattr(
        settings,
        "dq_execution_admission_enabled",
        False,
    )

    revoke(context)

    assert (
        settings.postgresql_profiling_execution_enabled
        is False
    )

    assert (
        settings.dq_execution_admission_enabled
        is False
    )
