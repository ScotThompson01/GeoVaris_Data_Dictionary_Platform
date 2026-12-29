"""Authenticated, read-only historical schema endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.api.dependencies.auth import (
    AuthenticatedSession,
    require_authenticated_session,
)
from app.db.session import get_db
from app.schemas.schema_history import (
    HistoricalComparison,
    HistoricalScanPage,
    HistoricalSnapshot,
)
from app.services.schema_history import (
    compare_schema_history,
    get_schema_snapshot,
    list_schema_history,
)


router = APIRouter()


@router.get(
    "/{data_source_id}",
    response_model=HistoricalScanPage,
)
def read_schema_history(
    data_source_id: UUID,
    response: Response,
    offset: int = Query(default=0, ge=0, le=1_000_000),
    limit: int = Query(default=25, ge=1, le=100),
    db: Session = Depends(get_db),
    session: AuthenticatedSession = Depends(
        require_authenticated_session
    ),
):
    response.headers["Cache-Control"] = "no-store"

    return list_schema_history(
        db,
        user_id=session.user.id,
        data_source_id=data_source_id,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/{data_source_id}/compare",
    response_model=HistoricalComparison,
)
def read_schema_comparison(
    data_source_id: UUID,
    previous_scan_id: UUID,
    current_scan_id: UUID,
    response: Response,
    offset: int = Query(default=0, ge=0, le=1_000_000),
    limit: int = Query(default=25, ge=1, le=100),
    db: Session = Depends(get_db),
    session: AuthenticatedSession = Depends(
        require_authenticated_session
    ),
):
    response.headers["Cache-Control"] = "no-store"

    return compare_schema_history(
        db,
        user_id=session.user.id,
        data_source_id=data_source_id,
        previous_scan_id=previous_scan_id,
        current_scan_id=current_scan_id,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/{data_source_id}/{scan_id}",
    response_model=HistoricalSnapshot,
)
def read_schema_snapshot(
    data_source_id: UUID,
    scan_id: UUID,
    response: Response,
    db: Session = Depends(get_db),
    session: AuthenticatedSession = Depends(
        require_authenticated_session
    ),
):
    response.headers["Cache-Control"] = "no-store"

    return get_schema_snapshot(
        db,
        user_id=session.user.id,
        data_source_id=data_source_id,
        scan_id=scan_id,
    )
