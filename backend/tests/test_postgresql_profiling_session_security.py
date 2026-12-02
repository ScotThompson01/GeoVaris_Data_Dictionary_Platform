"""Offline authenticated profiling security tests."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.services import postgresql_profiling_orchestration as service


@pytest.fixture
def context(monkeypatch):
    user_id = uuid4()
    source_id = uuid4()
    project_id = uuid4()
    token = SecretStr("synthetic-session-token")

    actor = SimpleNamespace(
        id=user_id,
        is_active=True,
    )

    session = SimpleNamespace(
        user_id=user_id,
        token_hash=sha256(
            token.get_secret_value().encode("utf-8")
        ).hexdigest(),
        revoked_at=None,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    grant = SimpleNamespace(
        user_id=user_id,
        project_id=project_id,
    )

    db = Mock()
    db.scalar.side_effect = [
        session,
        project_id,
        grant,
    ]

    monkeypatch.setattr(
        service, "_locked", Mock(return_value=actor)
    )

    return SimpleNamespace(
        actor=actor,
        session=session,
        grant=grant,
        project_id=project_id,
        db=db,
        args=dict(
            db=db,
            user_id=user_id,
            data_source_id=source_id,
            session_token=token,
        ),
    )


def test_valid_session_and_project(context):
    assert service._require_session_authority(
        **context.args
    ) == context.project_id


@pytest.mark.parametrize(
    "token",
    [None, "", "plaintext", SecretStr("")],
)
def test_invalid_token_rejected(context, token):
    context.args["session_token"] = token

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_session_authority(**context.args)

    context.db.scalar.assert_not_called()


def test_inactive_actor_rejected(context):
    context.actor.is_active = False

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_session_authority(**context.args)

    context.db.scalar.assert_not_called()


def test_revoked_session_rejected(context):
    context.session.revoked_at = datetime.now(timezone.utc)

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_session_authority(**context.args)


def test_expired_session_rejected(context):
    context.session.expires_at = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    )

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_session_authority(**context.args)


def test_wrong_session_actor_rejected(context):
    context.session.user_id = uuid4()

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_session_authority(**context.args)


def test_wrong_token_hash_rejected(context):
    context.session.token_hash = "0" * 64

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_session_authority(**context.args)


def test_wrong_project_grant_rejected(context):
    context.grant.project_id = uuid4()

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_session_authority(**context.args)


def test_missing_grant_rejected(context):
    context.db.scalar.side_effect = [
        context.session,
        context.project_id,
        None,
    ]

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._require_session_authority(**context.args)


def test_measurement_transaction_commits():
    db = Mock()
    result_id = uuid4()

    assert service._run_measurement_transaction(
        session_factory=lambda: db,
        stage=lambda session: result_id,
    ) == result_id

    db.commit.assert_called_once()
    db.close.assert_called_once()
    db.rollback.assert_not_called()


def test_measurement_transaction_rolls_back():
    db = Mock()

    def stage(session):
        raise RuntimeError("synthetic persistence failure")

    with pytest.raises(RuntimeError):
        service._run_measurement_transaction(
            session_factory=lambda: db,
            stage=stage,
        )

    db.rollback.assert_called_once()
    db.close.assert_called_once()
    db.commit.assert_not_called()


def test_commit_uncertainty_propagates():
    db = Mock()
    db.commit.side_effect = RuntimeError("uncertain commit")

    with pytest.raises(RuntimeError):
        service._run_measurement_transaction(
            session_factory=lambda: db,
            stage=lambda session: uuid4(),
        )

    db.commit.assert_called_once()
    db.rollback.assert_called_once()
    db.close.assert_called_once()


def test_invalid_result_identity_rolls_back():
    db = Mock()

    with pytest.raises(service.PostgreSQLProfilingOrchestrationError):
        service._run_measurement_transaction(
            session_factory=lambda: db,
            stage=lambda session: object(),
        )

    db.commit.assert_not_called()
    db.rollback.assert_called_once()
    db.close.assert_called_once()