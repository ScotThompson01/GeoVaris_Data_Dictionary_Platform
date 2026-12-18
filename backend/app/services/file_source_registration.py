"""Authorized management of trusted file source registrations.

Registration does not read source files or establish discovery
completeness. Historical snapshot activation is not performed here.
"""

import uuid
from pathlib import PureWindowsPath

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.file_source_registration import FileSourceRegistration
from app.schemas.file_source_registration import (
    FileSourceRegistrationUpdate,
)
from app.services.discovery_scope_verification import FileScopeBinding
from app.services.project_authorization import (
    require_data_source_connection_manager,
)


_FILE_SUFFIXES = {
    "csv": ".csv",
    "excel": ".xlsx",
}

_INVALID_FILENAME_CHARACTERS = frozenset('<>:"/\\|?*')


def validate_registered_file_name(
    file_name: str,
    source_type: str,
) -> None:
    """Require a portable filename, never a path or device name."""

    suffix = _FILE_SUFFIXES.get(source_type)

    if suffix is None:
        raise ValueError("Unsupported file source type.")

    if (
        not isinstance(file_name, str)
        or not 1 <= len(file_name) <= 255
        or len(file_name.encode("utf-8")) > 255
        or file_name in {".", ".."}
        or file_name != file_name.strip()
        or file_name.endswith(".")
        or any(
            char in _INVALID_FILENAME_CHARACTERS
            or ord(char) < 32
            or ord(char) == 127
            for char in file_name
        )
    ):
        raise ValueError("Invalid registered file name.")

    path = PureWindowsPath(file_name)

    if path.is_reserved():
        raise ValueError("Invalid registered file name.")

    if path.suffix.lower() != suffix:
        raise ValueError("File type does not match source type.")


def _require_file_source(
    db: Session,
    *,
    user_id: uuid.UUID,
    data_source_id: uuid.UUID,
    lock: bool,
) -> DataSource:
    """Authorize management before exposing registration details."""

    statement = select(DataSource).where(
        DataSource.id == data_source_id
    )

    if lock:
        statement = statement.with_for_update()

    source = db.scalar(statement)

    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Data source not found.",
        )

    try:
        require_data_source_connection_manager(
            db,
            user_id=user_id,
            project_id=source.project_id,
        )
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Data source not found.",
        ) from None

    if (
        source.source_type not in _FILE_SUFFIXES
        or source.connection_mode != "file"
        or not source.is_active
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Data source must be an active CSV or Excel file source.",
        )

    return source


def get_file_source_registration(
    db: Session,
    *,
    user_id: uuid.UUID,
    data_source_id: uuid.UUID,
) -> FileSourceRegistration:
    """Read registration details as an authorized manager."""

    _require_file_source(
        db,
        user_id=user_id,
        data_source_id=data_source_id,
        lock=False,
    )

    registration = db.get(
        FileSourceRegistration,
        data_source_id,
    )

    if registration is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File source registration not found.",
        )

    return registration


def stage_file_source_registration(
    db: Session,
    *,
    user_id: uuid.UUID,
    data_source_id: uuid.UUID,
    payload: FileSourceRegistrationUpdate,
) -> FileSourceRegistration:
    """Stage an authorized registration change.

    The caller owns the transaction and must commit or roll back.
    Revision zero means the caller expects no existing registration.
    """

    source = _require_file_source(
        db,
        user_id=user_id,
        data_source_id=data_source_id,
        lock=True,
    )

    try:
        validate_registered_file_name(
            payload.registered_file_name,
            source.source_type,
        )
    except (ValueError, UnicodeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid registered file name or file type.",
        ) from None

    registration = db.get(
        FileSourceRegistration,
        data_source_id,
        populate_existing=True,
    )

    if registration is None:
        if payload.expected_revision != 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Registration changed. Reload before updating.",
            )

        registration = FileSourceRegistration(
            data_source_id=source.id,
            registered_file_name=payload.registered_file_name,
            registration_revision=1,
            is_active=payload.is_active,
        )

        db.add(registration)

    else:
        if payload.expected_revision != registration.registration_revision:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Registration changed. Reload before updating.",
            )

        if (
            registration.registered_file_name
            != payload.registered_file_name
            or registration.is_active != payload.is_active
        ):
            registration.registered_file_name = (
                payload.registered_file_name
            )
            registration.is_active = payload.is_active
            registration.registration_revision += 1

    db.flush()

    return registration


def build_registered_file_binding(
    source: DataSource,
    registration: FileSourceRegistration | None,
) -> FileScopeBinding:
    """Build a binding from server-loaded records only.

    This helper is not an authorization boundary. Callers must
    authorize source access and load trusted registration records.
    The registration revision must be incorporated into future
    historical scope activation.
    """

    if (
        registration is None
        or not source.is_active
        or source.connection_mode != "file"
        or source.source_type not in _FILE_SUFFIXES
        or registration.data_source_id != source.id
        or not registration.is_active
        or type(registration.registration_revision) is not int
        or registration.registration_revision < 1
    ):
        raise ValueError("Active file registration required.")

    validate_registered_file_name(
        registration.registered_file_name,
        source.source_type,
    )

    return FileScopeBinding(
        project_id=source.project_id,
        data_source_id=source.id,
        source_type=source.source_type,
        registered_file_name=registration.registered_file_name,
    )
