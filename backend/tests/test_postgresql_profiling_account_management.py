"""Security contract for trusted PostgreSQL account approval creation.

These tests use synthetic metadata and mocked database sessions.
They never connect to a client database or authorize profiling.
"""

from datetime import datetime, timezone
from inspect import signature
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from pathlib import Path
import hashlib
from app.core.config import settings as tls_settings
from app.services.postgresql_tls_binding import PostgreSQLTLSBindingError, capture_postgresql_tls_binding
from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound

from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.models.postgresql_profiling_account_approval import (
    PostgreSQLProfilingAccountApprovalRecord,
)
from app.services.postgresql_profiling_account_management_authorization import (
    PostgreSQLProfilingAccountManagementError,
)


@pytest.fixture
def context(monkeypatch, compatibility_tls):
    from app.services import (
        postgresql_profiling_account_management as service,
    )

    actor_id = uuid4()
    project_id = uuid4()
    source_id = uuid4()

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
        verified_at=datetime.now(timezone.utc),
        host="synthetic.invalid",
        port=5432,
        database_name="synthetic_source",
    )

    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.side_effect = [
        source,
        identity,
        None,
    ]

    authority = MagicMock()

    monkeypatch.setattr(
        service,
        "require_account_management_authority",
        authority,
    )

    return SimpleNamespace(
        service=service,
        db=db,
        authority=authority,
        actor_id=actor_id,
        project_id=project_id,
        source_id=source_id,
        source=source,
        identity=identity,
    )


def create(context, **overrides):
    arguments = {
        "db": context.db,
        "actor_user_id": context.actor_id,
        "project_id": context.project_id,
        "data_source_id": context.source_id,
        "expected_connection_revision": 3,
        "username": "readonly_user",
    }

    arguments.update(overrides)

    return context.service.create_postgresql_profiling_account_approval(
        **arguments
    )


def assert_denied(context, **overrides):
    with pytest.raises(PostgreSQLProfilingAccountManagementError):
        create(context, **overrides)

    context.db.add.assert_not_called()
    context.db.add_all.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()
    context.db.delete.assert_not_called()


def assert_invalid_request(context, **overrides):
    assert_denied(context, **overrides)

    context.authority.assert_not_called()
    context.db.execute.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [None, "", "invalid", 1, True, object()],
)
def test_invalid_actor_identity_is_denied(context, value):
    assert_invalid_request(context, actor_user_id=value)


@pytest.mark.parametrize(
    "value",
    [None, "", "invalid", 1, True, object()],
)
def test_invalid_project_identity_is_denied(context, value):
    assert_invalid_request(context, project_id=value)


@pytest.mark.parametrize(
    "value",
    [None, "", "invalid", 1, True, object()],
)
def test_invalid_source_identity_is_denied(context, value):
    assert_invalid_request(context, data_source_id=value)


@pytest.mark.parametrize(
    "value",
    [None, False, True, 0, -1, 1.5, "3", 2147483648],
)
def test_invalid_expected_revision_is_denied(context, value):
    assert_invalid_request(
        context,
        expected_connection_revision=value,
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        " ",
        "\u00a0",
        "\u2003",
        "\x00",
        "name\x00suffix",
        "a" * 64,
        "\u00e9" * 32,
        "\ud800",
        123,
        True,
    ],
)
def test_invalid_username_is_denied(context, value):
    assert_invalid_request(context, username=value)


def test_missing_authority_prevents_source_lookup(context):
    context.authority.side_effect = (
        PostgreSQLProfilingAccountManagementError(
            "Explicit permission required."
        )
    )

    assert_denied(context)
    context.db.execute.assert_not_called()


def test_missing_source_is_denied(context):
    context.db.execute.return_value.scalar_one_or_none.side_effect = [
        None,
    ]

    assert_denied(context)
    assert context.db.execute.call_count == 1


def test_mismatched_source_identity_is_denied(context):
    context.source.id = uuid4()

    assert_denied(context)


def test_cross_project_source_is_denied(context):
    context.source.project_id = uuid4()

    assert_denied(context)
    assert context.db.execute.call_count == 1


@pytest.mark.parametrize(
    "value",
    [False, None, 0, 1, "true"],
)
def test_inactive_source_is_denied(context, value):
    context.source.is_active = value

    assert_denied(context)


@pytest.mark.parametrize(
    "value",
    ["csv", "excel", "sqlserver", "PostgreSQL", None],
)
def test_non_postgresql_source_is_denied(context, value):
    context.source.source_type = value

    assert_denied(context)


@pytest.mark.parametrize(
    "value",
    ["file", "manual", "", None],
)
def test_invalid_connection_mode_is_denied(context, value):
    context.source.connection_mode = value

    assert_denied(context)


def test_missing_connection_identity_is_denied(context):
    context.db.execute.return_value.scalar_one_or_none.side_effect = [
        context.source,
        None,
    ]

    assert_denied(context)


def test_mismatched_connection_identity_is_denied(context):
    context.identity.data_source_id = uuid4()

    assert_denied(context)


@pytest.mark.parametrize(
    "value",
    [False, None, 0, 1, "true"],
)
def test_unverified_connection_is_denied(context, value):
    context.identity.is_verified = value

    assert_denied(context)


@pytest.mark.parametrize(
    "value",
    [None, "", datetime(2026, 1, 1)],
)
def test_invalid_verification_timestamp_is_denied(context, value):
    context.identity.verified_at = value

    assert_denied(context)


@pytest.mark.parametrize(
    "value",
    [None, False, True, 0, -1, "3", 2, 4],
)
def test_invalid_or_stale_connection_revision_is_denied(
    context,
    value,
):
    context.identity.connection_revision = value

    assert_denied(context)


def test_duplicate_active_approval_is_denied(context):
    existing = SimpleNamespace(
        id=uuid4(),
        data_source_id=context.source_id,
        connection_revision=3,
        username="readonly_user",
        revoked_at=None,
    )

    context.db.execute.return_value.scalar_one_or_none.side_effect = [
        context.source,
        context.identity,
        existing,
    ]

    assert_denied(context)


def test_ambiguous_approval_lookup_is_denied(context):
    context.db.execute.return_value.scalar_one_or_none.side_effect = [
        context.source,
        context.identity,
        MultipleResultsFound(),
    ]

    assert_denied(context)


def test_authority_is_checked_before_source_lookup(context):
    order = []

    context.authority.side_effect = (
        lambda **kwargs: order.append("authority")
    )

    def execute(statement):
        order.append("lookup")
        return context.db.execute.return_value

    context.db.execute.side_effect = execute

    create(context)

    assert order == [
        "authority",
        "lookup",
        "lookup",
        "lookup",
    ]

    context.authority.assert_called_once_with(
        db=context.db,
        actor_user_id=context.actor_id,
        project_id=context.project_id,
    )


def test_source_identity_and_approval_queries_are_locked(context):
    create(context)

    calls = context.db.execute.call_args_list
    assert len(calls) == 3

    expected = [
        select(DataSource).where(
            DataSource.id == context.source_id,
            DataSource.project_id == context.project_id,
        ),
        select(PostgreSQLConnectionIdentity).where(
            PostgreSQLConnectionIdentity.data_source_id
            == context.source_id,
        ),
        select(PostgreSQLProfilingAccountApprovalRecord).where(
            PostgreSQLProfilingAccountApprovalRecord.data_source_id
            == context.source_id,
            PostgreSQLProfilingAccountApprovalRecord.connection_revision
            == 3,
            PostgreSQLProfilingAccountApprovalRecord.username
            == "readonly_user",
            PostgreSQLProfilingAccountApprovalRecord.revoked_at.is_(None),
        ),
    ]

    for call, query in zip(calls, expected):
        statement = call.args[0]

        query = query.execution_options(
            populate_existing=True,
            autoflush=False,
        ).with_for_update()

        assert statement.compare(query)
        assert statement._for_update_arg is not None

        options = statement.get_execution_options()

        assert options["populate_existing"] is True
        assert options["autoflush"] is False


@pytest.mark.parametrize(
    "username",
    [
        "readonly_user",
        "ReadOnly_User",
        "  exact_name  ",
        "quoted\"name",
        "\u00e9" * 31 + "a",
        "a" * 63,
    ],
)
def test_success_preserves_exact_approved_username(
    context,
    username,
):
    record = create(context, username=username)

    assert isinstance(
        record,
        PostgreSQLProfilingAccountApprovalRecord,
    )

    assert isinstance(record.id, UUID)
    assert record.data_source_id == context.source_id
    assert record.connection_revision == 3
    assert record.username == username
    assert record.approved_by_user_id == context.actor_id
    assert record.revoked_at is None
    assert record.revoked_by_user_id is None

    from app.models.postgresql_profiling_account_audit_event import (
        PostgreSQLProfilingAccountAuditEvent,
    )

    staged = [
        call.args[0]
        for call in context.db.add.call_args_list
    ]

    assert len(staged) == 2
    assert staged[0] is record

    event = staged[1]

    assert isinstance(
        event,
        PostgreSQLProfilingAccountAuditEvent,
    )

    assert isinstance(event.id, UUID)
    assert event.project_id == context.project_id
    assert event.actor_user_id == context.actor_id
    assert event.approval_id == record.id
    assert event.event_type == "account.approved"
    assert event.created_at is None
    assert event.approval is record

    context.db.add_all.assert_not_called()


def test_approval_timestamp_is_not_caller_controlled(context):
    record = create(context)

    assert record.approved_at is None

    parameters = signature(
        context.service.create_postgresql_profiling_account_approval
    ).parameters

    assert "approved_at" not in parameters
    assert "approved_by_user_id" not in parameters


def test_creation_preserves_caller_transaction(context):
    create(context)

    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()
    context.db.delete.assert_not_called()


def test_creation_accepts_no_credentials(context):
    parameters = signature(
        context.service.create_postgresql_profiling_account_approval
    ).parameters

    assert set(parameters) == {
        "db",
        "actor_user_id",
        "project_id",
        "data_source_id",
        "expected_connection_revision",
        "username",
    }


def test_creation_denial_does_not_expose_identifiers(context):
    context.identity.connection_revision = 4

    username = "synthetic_sensitive_account"

    with pytest.raises(
        PostgreSQLProfilingAccountManagementError
    ) as exc:
        create(context, username=username)

    message = str(exc.value)

    assert username not in message
    assert str(context.actor_id) not in message
    assert str(context.project_id) not in message
    assert str(context.source_id) not in message


def test_creation_does_not_enable_profiling(context):
    from app.core.config import settings

    assert settings.postgresql_profiling_execution_enabled is False
    assert settings.dq_execution_admission_enabled is False

    create(context)

    assert settings.postgresql_profiling_execution_enabled is False
    assert settings.dq_execution_admission_enabled is False

@pytest.fixture
def compatibility_tls(tmp_path, monkeypatch):
    ca = tmp_path / "compatibility-ca.pem"
    ca.write_bytes(b"synthetic compatibility CA")
    monkeypatch.setattr(tls_settings, "postgresql_verification_ssl_root_cert", str(ca))
    return capture_postgresql_tls_binding(settings=tls_settings)
