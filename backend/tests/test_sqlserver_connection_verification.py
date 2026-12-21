"""Offline SQL Server registration verification regression."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

import app.db.base

from app.services import sqlserver_connection_verification as service


ERROR = service.SQLServerConnectionVerificationError


@pytest.fixture
def context(monkeypatch):
    source_id = UUID(int=2)
    project_id = UUID(int=1)

    source = SimpleNamespace(
        id=source_id,
        project_id=project_id,
        source_type="sql_server",
        connection_mode="database",
        is_active=True,
    )

    registration = SimpleNamespace(
        data_source_id=source_id,
        host="wp7sql",
        port=1433,
        database_name="Synthetic",
        connection_revision=1,
        is_verified=False,
        verified_at=None,
        verified_trust_sha256=None,
    )

    identity = SimpleNamespace(
        project_id=project_id,
        data_source_id=source_id,
        source_type="sql_server",
        connection_revision=1,
        principal="reader",
        server_identity="synthetic-server",
        database_identity="5",
        trust_fingerprint="a" * 64,
    )

    approval = SimpleNamespace(
        identity=identity,
        format_version=2,
        technical_fields=(("dbo", "customers", object()),),
    )

    policy = SimpleNamespace(
        enabled=True,
        encryption_mode="strict",
    )

    binding = SimpleNamespace(sha256="a" * 64)

    observed = SimpleNamespace(
        database_name="Synthetic",
        principal="reader",
        original_login="reader",
        server_identity="synthetic-server",
        database_identity="5",
        server_port=1433,
    )

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"

    db.scalar.side_effect = [
        source,
        registration,
        source,
        registration,
    ]

    connection = MagicMock()
    cursor = connection.cursor.return_value

    authorize = MagicMock()
    load_approval = MagicMock(return_value=approval)
    load_policy = MagicMock(return_value=policy)
    capture = MagicMock(return_value=binding)
    read_identity = MagicMock(return_value=observed)

    @contextmanager
    def protected(**kwargs):
        yield connection, "10.20.30.8"

    connect = MagicMock(side_effect=protected)

    replacements = {
        "require_data_source_connection_manager": authorize,
        "load_sqlserver_discovery_approval": load_approval,
        "load_sqlserver_deployment_policy": load_policy,
        "capture_sqlserver_tls_binding": capture,
        "open_protected_sqlserver_connection": connect,
        "_read_session_identity": read_identity,
    }

    for name, implementation in replacements.items():
        monkeypatch.setattr(service, name, implementation)

    return SimpleNamespace(
        db=db,
        source=source,
        registration=registration,
        identity=identity,
        approval=approval,
        policy=policy,
        binding=binding,
        observed=observed,
        authorize=authorize,
        load_approval=load_approval,
        load_policy=load_policy,
        capture=capture,
        read_identity=read_identity,
        connect=connect,
        cursor=cursor,
        arguments={
            "user_id": UUID(int=3),
            "data_source_id": source_id,
            "expected_revision": 1,
            "username": "reader",
            "password": SecretStr("synthetic-password"),
        },
    )


def run(context, **changes):
    return service.stage_sqlserver_connection_verification(
        context.db,
        **{**context.arguments, **changes},
    )


def rejected(context):
    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()
    context.db.delete.assert_not_called()
    context.db.flush.assert_not_called()

    assert context.registration.is_verified is False
    assert context.registration.verified_at is None
    assert context.registration.verified_trust_sha256 is None


def test_successful_verification(context):
    result = run(context)

    assert result is context.registration
    assert result.is_verified is True
    assert result.verified_at.utcoffset() is not None
    assert result.verified_trust_sha256 == "a" * 64

    context.db.flush.assert_called_once()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()
    context.db.delete.assert_not_called()

    assert context.authorize.call_count == 2
    assert context.load_approval.call_count == 2
    assert context.load_policy.call_count == 2
    assert context.capture.call_count == 2

    context.connect.assert_called_once()
    context.cursor.close.assert_called_once()


def test_registered_destination_used(context):
    run(context)

    arguments = context.connect.call_args.kwargs

    assert arguments["host"] == "wp7sql"
    assert arguments["port"] == 1433
    assert arguments["database"] == "Synthetic"
    assert arguments["username"] == "reader"
    assert arguments["verified_trust_sha256"] == "a" * 64


def test_session_identity_bound_to_approved_ip(context):
    run(context)

    arguments = context.read_identity.call_args.kwargs

    assert arguments["address"] == "10.20.30.8"
    assert arguments["port"] == 1433
    assert arguments["database_name"] == "Synthetic"


@pytest.mark.parametrize(
    "argument,value",
    [
        ("user_id", None),
        ("user_id", "invalid"),
        ("data_source_id", None),
        ("data_source_id", "invalid"),
        ("expected_revision", 0),
        ("expected_revision", -1),
        ("expected_revision", True),
        ("expected_revision", 1.0),
        ("username", ""),
        ("username", " reader"),
        ("username", "reader "),
        ("username", None),
        ("password", None),
        ("password", "plaintext"),
        ("password", SecretStr("")),
    ],
)
def test_invalid_request_rejected(context, argument, value):
    with pytest.raises(ERROR):
        run(context, **{argument: value})

    context.connect.assert_not_called()
    rejected(context)


def test_postgresql_locking_required(context):
    context.db.get_bind.return_value.dialect.name = "sqlite"

    with pytest.raises(ERROR):
        run(context)

    context.connect.assert_not_called()
    rejected(context)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("is_active", False),
        ("source_type", "postgresql"),
        ("connection_mode", "file"),
        ("id", UUID(int=90)),
    ],
)
def test_invalid_source_rejected(context, attribute, value):
    setattr(context.source, attribute, value)

    with pytest.raises(ERROR):
        run(context)

    context.connect.assert_not_called()
    rejected(context)


def test_missing_source_rejected(context):
    context.db.scalar.side_effect = [None]

    with pytest.raises(ERROR):
        run(context)

    rejected(context)


def test_missing_registration_rejected(context):
    context.db.scalar.side_effect = [context.source, None]

    with pytest.raises(ERROR):
        run(context)

    context.connect.assert_not_called()
    rejected(context)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("connection_revision", 2),
        ("connection_revision", True),
        ("data_source_id", UUID(int=8)),
    ],
)
def test_registration_identity_rejected(context, attribute, value):
    setattr(context.registration, attribute, value)

    with pytest.raises(ERROR):
        run(context)

    context.connect.assert_not_called()
    rejected(context)


def test_unauthorized_manager_rejected(context):
    context.authorize.side_effect = HTTPException(status_code=403)

    with pytest.raises(HTTPException) as error:
        run(context)

    assert error.value.status_code == 403

    context.connect.assert_not_called()
    rejected(context)


def test_late_authorization_revocation(context):
    context.authorize.side_effect = [
        None,
        HTTPException(status_code=403),
    ]

    with pytest.raises(HTTPException) as error:
        run(context)

    assert error.value.status_code == 403

    context.connect.assert_called_once()
    rejected(context)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("project_id", UUID(int=9)),
        ("data_source_id", UUID(int=9)),
        ("source_type", "postgresql"),
        ("connection_revision", 2),
        ("principal", "wrong-reader"),
        ("trust_fingerprint", "b" * 64),
    ],
)
def test_approval_identity_mismatch(context, attribute, value):
    setattr(context.identity, attribute, value)

    with pytest.raises(ERROR):
        run(context)

    context.connect.assert_not_called()
    rejected(context)


@pytest.mark.parametrize("version", [1, 3, True, None])
def test_version_two_required(context, version):
    context.approval.format_version = version

    with pytest.raises(ERROR):
        run(context)

    context.connect.assert_not_called()
    rejected(context)


def test_empty_technical_approval_rejected(context):
    context.approval.technical_fields = ()

    with pytest.raises(ERROR):
        run(context)

    context.connect.assert_not_called()
    rejected(context)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("enabled", False),
        ("encryption_mode", "mandatory"),
        ("encryption_mode", "optional"),
    ],
)
def test_invalid_deployment_policy(context, attribute, value):
    setattr(context.policy, attribute, value)

    with pytest.raises(ERROR):
        run(context)

    context.connect.assert_not_called()
    rejected(context)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("database_name", "DifferentDatabase"),
        ("principal", "different-reader"),
        ("original_login", "different-login"),
        ("server_identity", "different-server"),
        ("database_identity", "99"),
        ("server_port", 1434),
    ],
)
def test_observation_identity_mismatch(context, attribute, value):
    setattr(context.observed, attribute, value)

    with pytest.raises(ERROR):
        run(context)

    context.cursor.close.assert_called_once()
    rejected(context)


def test_changed_approval_rejected(context):
    context.load_approval.side_effect = [
        context.approval,
        SimpleNamespace(format_version=1),
    ]

    with pytest.raises(ERROR):
        run(context)

    rejected(context)


def test_changed_policy_rejected(context):
    context.load_policy.side_effect = [
        context.policy,
        SimpleNamespace(enabled=False),
    ]

    with pytest.raises(ERROR):
        run(context)

    rejected(context)


def test_changed_binding_rejected(context):
    context.capture.side_effect = [
        context.binding,
        SimpleNamespace(sha256="b" * 64),
    ]

    with pytest.raises(ERROR):
        run(context)

    rejected(context)


def test_changed_registration_rejected(context):
    changed = SimpleNamespace(**vars(context.registration))
    changed.connection_revision = 2

    context.db.scalar.side_effect = [
        context.source,
        context.registration,
        context.source,
        changed,
    ]

    with pytest.raises(ERROR):
        run(context)

    rejected(context)


def test_changed_destination_rejected(context):
    changed = SimpleNamespace(**vars(context.registration))
    changed.database_name = "DifferentDatabase"

    context.db.scalar.side_effect = [
        context.source,
        context.registration,
        context.source,
        changed,
    ]

    with pytest.raises(ERROR):
        run(context)

    rejected(context)


def test_changed_project_rejected(context):
    changed = SimpleNamespace(**vars(context.source))
    changed.project_id = UUID(int=90)

    context.db.scalar.side_effect = [
        context.source,
        context.registration,
        changed,
        context.registration,
    ]

    with pytest.raises(ERROR):
        run(context)

    rejected(context)


def test_transport_error_sanitized(context):
    context.connect.side_effect = RuntimeError(
        "synthetic-password"
    )

    with pytest.raises(ERROR) as error:
        run(context)

    assert "synthetic-password" not in str(error.value)
    rejected(context)


def test_cursor_failure_sanitized(context):
    context.read_identity.side_effect = RuntimeError(
        "synthetic-password"
    )

    with pytest.raises(ERROR) as error:
        run(context)

    assert "synthetic-password" not in str(error.value)
    context.cursor.close.assert_called_once()
    rejected(context)


def test_flush_failure_rolls_back(context):
    context.db.flush.side_effect = RuntimeError(
        "synthetic-password"
    )

    with pytest.raises(ERROR) as error:
        run(context)

    assert "synthetic-password" not in str(error.value)
    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()
