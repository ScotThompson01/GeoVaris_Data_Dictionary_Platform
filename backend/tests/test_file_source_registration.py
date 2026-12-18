"""Security and transaction tests for trusted file registration."""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from app.api.routes.file_source_registrations import (
    get_file_registration_route,
    put_file_registration_route,
)
from app.models.file_source_registration import FileSourceRegistration
from app.schemas.file_source_registration import (
    FileSourceRegistrationUpdate,
)
from app.services.discovery_scope_verification import inspect_file_scope
from app.services.file_source_registration import (
    build_registered_file_binding,
    get_file_source_registration,
    stage_file_source_registration,
    validate_registered_file_name,
)


AUTHORIZATION = (
    "app.services.file_source_registration."
    "require_data_source_connection_manager"
)

API_SERVICE = (
    "app.api.routes.file_source_registrations."
    "stage_file_source_registration"
)

API_READ = (
    "app.api.routes.file_source_registrations."
    "get_file_source_registration"
)


@pytest.fixture
def context():
    source = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        source_type="csv",
        connection_mode="file",
        is_active=True,
    )

    session = SimpleNamespace(
        user=SimpleNamespace(id=uuid.uuid4())
    )

    db = MagicMock()
    db.scalar.return_value = source
    db.get.return_value = None

    return db, source, session


def payload(
    name="customers.csv",
    revision=0,
    active=True,
):
    return FileSourceRegistrationUpdate(
        registered_file_name=name,
        expected_revision=revision,
        is_active=active,
    )


def existing_registration(source, revision=1):
    now = datetime.now(timezone.utc)

    return FileSourceRegistration(
        data_source_id=source.id,
        registered_file_name="customers.csv",
        registration_revision=revision,
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def stage(context, request=None):
    db, source, session = context

    return stage_file_source_registration(
        db,
        user_id=session.user.id,
        data_source_id=source.id,
        payload=request if request is not None else payload(),
    )


def test_missing_source_rejected(context):
    db, source, session = context
    db.scalar.return_value = None

    with pytest.raises(HTTPException) as exc:
        stage(context)

    assert exc.value.status_code == 404
    db.add.assert_not_called()
    db.flush.assert_not_called()


@pytest.mark.parametrize("code", [403, 404])
def test_unauthorized_registration_rejected(context, code):
    db, source, session = context

    with patch(
        AUTHORIZATION,
        side_effect=HTTPException(code, "Denied"),
    ):
        with pytest.raises(HTTPException) as exc:
            stage(context)

    assert exc.value.status_code == code
    db.get.assert_not_called()
    db.add.assert_not_called()
    db.flush.assert_not_called()


@pytest.mark.parametrize(
    "source_type,mode,active",
    [
        ("postgresql", "database", True),
        ("sql_server", "database", True),
        ("csv", "database", True),
        ("csv", "file", False),
    ],
)
def test_incompatible_source_rejected(
    context, source_type, mode, active
):
    db, source, session = context

    source.source_type = source_type
    source.connection_mode = mode
    source.is_active = active

    with patch(AUTHORIZATION):
        with pytest.raises(HTTPException) as exc:
            stage(context)

    assert exc.value.status_code == 400
    db.flush.assert_not_called()


@pytest.mark.parametrize(
    "name",
    [
        "../customers.csv",
        "..\\customers.csv",
        "/customers.csv",
        "C:\\customers.csv",
        "customers.csv:stream",
        " customers.csv",
        "customers.csv ",
        "customers.csv.",
        "customers.xlsx",
        "CON.csv",
        "NUL.csv",
        "COM1.csv",
        "bad?.csv",
        "bad\x00.csv",
        "bad\n.csv",
        "a" * 256 + ".csv",
    ],
)
def test_invalid_filename_rejected(name):
    with pytest.raises(ValueError):
        validate_registered_file_name(name, "csv")


@pytest.mark.parametrize(
    "name,source_type",
    [
        ("customers.csv", "csv"),
        ("CUSTOMERS.CSV", "csv"),
        ("customer records.csv", "csv"),
        ("customers.xlsx", "excel"),
    ],
)
def test_valid_filename_accepted(name, source_type):
    validate_registered_file_name(name, source_type)


def test_invalid_filename_rejected_by_service(context):
    db, source, session = context

    with patch(AUTHORIZATION):
        with pytest.raises(HTTPException) as exc:
            stage(context, payload("../customers.csv"))

    assert exc.value.status_code == 400
    db.flush.assert_not_called()


def test_new_registration_starts_at_revision_one(context):
    db, source, session = context

    with patch(AUTHORIZATION) as authorize:
        registration = stage(context)

    authorize.assert_called_once_with(
        db,
        user_id=session.user.id,
        project_id=source.project_id,
    )

    assert registration.data_source_id == source.id
    assert registration.registered_file_name == "customers.csv"
    assert registration.registration_revision == 1
    assert registration.is_active is True

    db.add.assert_called_once_with(registration)
    db.flush.assert_called_once()
    db.commit.assert_not_called()


def test_parent_source_is_locked(context):
    db, source, session = context

    with patch(AUTHORIZATION):
        stage(context)

    statement = db.scalar.call_args.args[0]

    assert statement._for_update_arg is not None


def test_missing_registration_with_stale_revision(context):
    db, source, session = context

    with patch(AUTHORIZATION):
        with pytest.raises(HTTPException) as exc:
            stage(context, payload(revision=1))

    assert exc.value.status_code == 409
    db.add.assert_not_called()
    db.flush.assert_not_called()


@pytest.mark.parametrize("revision", [0, 1, 3])
def test_stale_existing_revision_rejected(context, revision):
    db, source, session = context

    registration = existing_registration(source, revision=2)
    db.get.return_value = registration

    with patch(AUTHORIZATION):
        with pytest.raises(HTTPException) as exc:
            stage(context, payload(revision=revision))

    assert exc.value.status_code == 409
    assert registration.registration_revision == 2
    db.flush.assert_not_called()


def test_unchanged_registration_preserves_revision(context):
    db, source, session = context

    registration = existing_registration(source)
    db.get.return_value = registration

    with patch(AUTHORIZATION):
        result = stage(context, payload(revision=1))

    assert result is registration
    assert result.registration_revision == 1
    db.commit.assert_not_called()


def test_filename_change_and_reversal_increment_revision(context):
    db, source, session = context

    registration = existing_registration(source)
    db.get.return_value = registration

    with patch(AUTHORIZATION):
        stage(context, payload("new.csv", revision=1))

        assert registration.registration_revision == 2

        stage(context, payload("customers.csv", revision=2))

    assert registration.registered_file_name == "customers.csv"
    assert registration.registration_revision == 3


def test_deactivation_and_reactivation_increment_revision(context):
    db, source, session = context

    registration = existing_registration(source)
    db.get.return_value = registration

    with patch(AUTHORIZATION):
        stage(context, payload(revision=1, active=False))

        assert registration.is_active is False
        assert registration.registration_revision == 2

        stage(context, payload(revision=2, active=True))

    assert registration.is_active is True
    assert registration.registration_revision == 3


def test_read_requires_management_permission(context):
    db, source, session = context

    with patch(
        AUTHORIZATION,
        side_effect=HTTPException(403, "Denied"),
    ):
        with pytest.raises(HTTPException) as exc:
            get_file_source_registration(
                db,
                user_id=session.user.id,
                data_source_id=source.id,
            )

    assert exc.value.status_code == 403
    db.get.assert_not_called()


def test_missing_registration_read_rejected(context):
    db, source, session = context

    with patch(AUTHORIZATION):
        with pytest.raises(HTTPException) as exc:
            get_file_source_registration(
                db,
                user_id=session.user.id,
                data_source_id=source.id,
            )

    assert exc.value.status_code == 404


def test_binding_rejects_missing_registration(context):
    db, source, session = context

    with pytest.raises(ValueError):
        build_registered_file_binding(source, None)


def test_binding_rejects_inactive_registration(context):
    db, source, session = context

    registration = existing_registration(source)
    registration.is_active = False

    with pytest.raises(ValueError):
        build_registered_file_binding(source, registration)


def test_binding_rejects_inactive_source(context):
    db, source, session = context

    registration = existing_registration(source)
    source.is_active = False

    with pytest.raises(ValueError):
        build_registered_file_binding(source, registration)


def test_binding_rejects_cross_source_registration(context):
    db, source, session = context

    registration = existing_registration(source)
    registration.data_source_id = uuid.uuid4()

    with pytest.raises(ValueError):
        build_registered_file_binding(source, registration)


def test_binding_rejects_invalid_revision(context):
    db, source, session = context

    registration = existing_registration(source, revision=0)

    with pytest.raises(ValueError):
        build_registered_file_binding(source, registration)


def test_binding_prevents_filename_substitution(context, tmp_path):
    db, source, session = context

    registration = existing_registration(source)

    binding = build_registered_file_binding(
        source,
        registration,
    )

    assert binding.project_id == source.project_id
    assert binding.data_source_id == source.id

    (tmp_path / "customers.csv").write_text(
        "id\n1\n", encoding="utf-8"
    )

    (tmp_path / "other.csv").write_text(
        "id\n2\n", encoding="utf-8"
    )

    evidence = inspect_file_scope(
        tmp_path,
        binding,
        "customers.csv",
    )

    assert evidence.scope_id.startswith("file:v1:")

    with pytest.raises(ValueError):
        inspect_file_scope(
            tmp_path,
            binding,
            "other.csv",
        )


@pytest.mark.parametrize(
    "extra",
    [
        {"project_id": str(uuid.uuid4())},
        {"approved_root": "/unapproved"},
        {"verified_scope_id": "untrusted"},
        {"registration_revision": 99},
    ],
)
def test_request_rejects_server_controlled_fields(extra):
    with pytest.raises(ValidationError):
        FileSourceRegistrationUpdate(
            registered_file_name="customers.csv",
            expected_revision=0,
            **extra,
        )


@pytest.mark.parametrize("revision", [-1, True, "1"])
def test_request_rejects_invalid_revision(revision):
    with pytest.raises(ValidationError):
        payload(revision=revision)


def test_api_commits_successful_registration(context):
    db, source, session = context

    registration = existing_registration(source)

    with patch(API_SERVICE, return_value=registration):
        response = put_file_registration_route(
            source.id,
            payload(),
            db=db,
            session=session,
        )

    assert response.registration_revision == 1
    assert response.data_source_id == source.id

    db.refresh.assert_called_once_with(registration)
    db.commit.assert_called_once()
    db.rollback.assert_not_called()


@pytest.mark.parametrize("code", [400, 403, 404, 409])
def test_api_rolls_back_rejected_registration(context, code):
    db, source, session = context

    with patch(
        API_SERVICE,
        side_effect=HTTPException(code, "Rejected"),
    ):
        with pytest.raises(HTTPException) as exc:
            put_file_registration_route(
                source.id,
                payload(),
                db=db,
                session=session,
            )

    assert exc.value.status_code == code
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_api_sanitizes_integrity_failure(context):
    db, source, session = context

    with patch(
        API_SERVICE,
        side_effect=IntegrityError(
            "private statement",
            {},
            Exception("private details"),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            put_file_registration_route(
                source.id,
                payload(),
                db=db,
                session=session,
            )

    assert exc.value.status_code == 409
    assert "private" not in exc.value.detail
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_api_rolls_back_commit_failure(context):
    db, source, session = context

    registration = existing_registration(source)

    db.commit.side_effect = RuntimeError(
        "private database details"
    )

    with patch(API_SERVICE, return_value=registration):
        with pytest.raises(HTTPException) as exc:
            put_file_registration_route(
                source.id,
                payload(),
                db=db,
                session=session,
            )

    assert exc.value.status_code == 500
    assert "private" not in exc.value.detail
    db.rollback.assert_called_once()


def test_api_read_does_not_commit(context):
    db, source, session = context

    registration = existing_registration(source)

    with patch(API_READ, return_value=registration):
        response = get_file_registration_route(
            source.id,
            db=db,
            session=session,
        )

    assert response.data_source_id == source.id
    db.commit.assert_not_called()


def test_api_read_sanitizes_failure(context):
    db, source, session = context

    with patch(
        API_READ,
        side_effect=RuntimeError("private details"),
    ):
        with pytest.raises(HTTPException) as exc:
            get_file_registration_route(
                source.id,
                db=db,
                session=session,
            )

    assert exc.value.status_code == 500
    assert "private" not in exc.value.detail
    db.rollback.assert_called_once()
