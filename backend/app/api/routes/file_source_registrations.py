"""Authorized management endpoints for file source registrations.

This router does not execute discovery or activate historical
snapshot creation.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.dependencies.auth import (
    AuthenticatedSession,
    require_authenticated_session,
)
from app.db.session import get_db
from app.schemas.file_source_registration import (
    FileSourceRegistrationRead,
    FileSourceRegistrationUpdate,
)
from app.services.file_source_registration import (
    get_file_source_registration,
    stage_file_source_registration,
)


router = APIRouter()


@router.get(
    "/{data_source_id}/file-registration",
    response_model=FileSourceRegistrationRead,
)
def get_file_registration_route(
    data_source_id: uuid.UUID,
    db: Session = Depends(get_db),
    session: AuthenticatedSession = Depends(
        require_authenticated_session
    ),
) -> FileSourceRegistrationRead:
    """Retrieve registration as an authorized connection manager."""

    try:
        registration = get_file_source_registration(
            db,
            user_id=session.user.id,
            data_source_id=data_source_id,
        )

        return FileSourceRegistrationRead.model_validate(
            registration
        )

    except HTTPException:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="File registration could not be retrieved.",
        ) from None


@router.put(
    "/{data_source_id}/file-registration",
    response_model=FileSourceRegistrationRead,
)
def put_file_registration_route(
    data_source_id: uuid.UUID,
    payload: FileSourceRegistrationUpdate,
    db: Session = Depends(get_db),
    session: AuthenticatedSession = Depends(
        require_authenticated_session
    ),
) -> FileSourceRegistrationRead:
    """Create or update an authorized file registration."""

    try:
        registration = stage_file_source_registration(
            db,
            user_id=session.user.id,
            data_source_id=data_source_id,
            payload=payload,
        )

        db.refresh(registration)

        response = FileSourceRegistrationRead.model_validate(
            registration
        )

        db.commit()

        return response

    except HTTPException:
        db.rollback()
        raise

    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="File registration conflict. Reload and try again.",
        ) from None

    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="File registration could not be saved.",
        ) from None
