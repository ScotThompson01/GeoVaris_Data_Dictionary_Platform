"""Security contract for PostgreSQL profiling account management.

These tests define the dedicated project permission and locked
authorization boundary. They do not authorize profiling execution
or connect to a client database.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.project_access import ProjectAccess
from app.models.user import User


def authorization_module():
    from app.services import (
        postgresql_profiling_account_management_authorization,
    )

    return postgresql_profiling_account_management_authorization


@pytest.fixture
def context():
    actor_id = uuid4()
    project_id = uuid4()

    actor = SimpleNamespace(
        id=actor_id,
        is_active=True,
        is_installation_admin=False,
    )

    grant = SimpleNamespace(
        id=uuid4(),
        user_id=actor_id,
        project_id=project_id,
        can_manage_postgresql_profiling_accounts=True,
    )

    db = MagicMock()
    db.scalar.side_effect = [actor, grant]

    return SimpleNamespace(
        db=db,
        actor=actor,
        grant=grant,
        actor_id=actor_id,
        project_id=project_id,
    )


def authorize(context, **overrides):
    arguments = {
        "db": context.db,
        "actor_user_id": context.actor_id,
        "project_id": context.project_id,
    }
    arguments.update(overrides)

    return authorization_module().require_account_management_authority(
        **arguments
    )


def assert_denied(context, **overrides):
    with pytest.raises(
        authorization_module().PostgreSQLProfilingAccountManagementError
    ):
        authorize(context, **overrides)

    context.db.add.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()
    context.db.delete.assert_not_called()


def test_dedicated_permission_exists_and_defaults_to_denied():
    column = ProjectAccess.__table__.c[
        "can_manage_postgresql_profiling_accounts"
    ]

    assert column.nullable is False
    assert column.default is not None
    assert column.default.arg is False
    assert column.server_default is not None
    assert str(column.server_default.arg).lower() == "false"


@pytest.mark.parametrize(
    "value",
    [None, "", "not-a-uuid", 1, True, object()],
)
def test_invalid_actor_identity_is_denied(context, value):
    assert_denied(context, actor_user_id=value)
    context.db.scalar.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [None, "", "not-a-uuid", 1, True, object()],
)
def test_invalid_project_identity_is_denied(context, value):
    assert_denied(context, project_id=value)
    context.db.scalar.assert_not_called()


def test_missing_actor_is_denied(context):
    context.db.scalar.side_effect = [None]

    assert_denied(context)
    assert context.db.scalar.call_count == 1


@pytest.mark.parametrize("value", [False, None, 0, 1, "true"])
def test_inactive_or_invalid_actor_status_is_denied(context, value):
    context.actor.is_active = value

    assert_denied(context)


def test_mismatched_actor_identity_is_denied(context):
    context.actor.id = uuid4()

    assert_denied(context)


def test_missing_project_grant_is_denied(context):
    context.db.scalar.side_effect = [context.actor, None]

    assert_denied(context)


def test_installation_administrator_has_no_implicit_bypass(context):
    context.actor.is_installation_admin = True
    context.db.scalar.side_effect = [context.actor, None]

    assert_denied(context)


@pytest.mark.parametrize("value", [False, None, 0, 1, "true"])
def test_explicit_permission_must_be_literal_true(context, value):
    context.grant.can_manage_postgresql_profiling_accounts = value

    assert_denied(context)


def test_connection_management_permission_is_not_sufficient(context):
    context.grant.can_manage_data_source_connections = True
    context.grant.can_manage_postgresql_profiling_accounts = False

    assert_denied(context)


def test_rule_approval_permission_is_not_sufficient(context):
    context.grant.can_approve_dq_rules = True
    context.grant.can_manage_postgresql_profiling_accounts = False

    assert_denied(context)


def test_mismatched_grant_user_is_denied(context):
    context.grant.user_id = uuid4()

    assert_denied(context)


def test_cross_project_grant_is_denied(context):
    context.grant.project_id = uuid4()

    assert_denied(context)


def test_explicit_standard_user_permission_is_authorized(context):
    assert authorize(context) is None
    assert context.db.scalar.call_count == 2


def test_explicit_administrator_permission_is_authorized(context):
    context.actor.is_installation_admin = True

    assert authorize(context) is None
    assert context.db.scalar.call_count == 2


def test_actor_and_grant_are_locked_in_order(context):
    authorize(context)

    calls = context.db.scalar.call_args_list
    assert len(calls) == 2

    actor_query = calls[0].args[0]
    grant_query = calls[1].args[0]

    expected_actor = (
        select(User)
        .where(User.id == context.actor_id)
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
        .with_for_update()
    )

    expected_grant = (
        select(ProjectAccess)
        .where(
            ProjectAccess.user_id == context.actor_id,
            ProjectAccess.project_id == context.project_id,
        )
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
        .with_for_update()
    )

    assert actor_query.compare(expected_actor)
    assert grant_query.compare(expected_grant)

    for statement in (actor_query, grant_query):
        options = statement.get_execution_options()

        assert options["populate_existing"] is True
        assert options["autoflush"] is False
        assert statement._for_update_arg is not None


def test_success_does_not_modify_or_end_transaction(context):
    authorize(context)

    context.db.add.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()
    context.db.delete.assert_not_called()


def test_permission_denial_does_not_expose_identifiers(context):
    context.grant.can_manage_postgresql_profiling_accounts = False

    with pytest.raises(
        authorization_module().PostgreSQLProfilingAccountManagementError
    ) as exc:
        authorize(context)

    message = str(exc.value)

    assert str(context.actor_id) not in message
    assert str(context.project_id) not in message
    assert str(context.grant.id) not in message


def test_permission_authorization_does_not_enable_execution(context):
    from app.core.config import settings

    assert settings.postgresql_profiling_execution_enabled is False
    assert settings.dq_execution_admission_enabled is False

    authorize(context)

    assert settings.postgresql_profiling_execution_enabled is False
    assert settings.dq_execution_admission_enabled is False
