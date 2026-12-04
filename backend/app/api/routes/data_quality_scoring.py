"""Authenticated, read-only Data Quality scoring endpoint."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from app.api.dependencies.auth import (
    AuthenticatedSession,
    require_authenticated_session,
)
from app.db.session import get_db
from app.schemas.data_quality_scoring import ProjectQualityScores
from app.services.data_quality_score_aggregation import load_project_scores


router = APIRouter()


@router.get(
    "/{project_id}/quality-scores",
    response_model=ProjectQualityScores,
)
def get_project_quality_scores(
    project_id: UUID,
    response: Response,
    db: Session = Depends(get_db),
    session: AuthenticatedSession = Depends(require_authenticated_session),
):
    """Return current aggregate quality scores for an authorized project."""

    response.headers["Cache-Control"] = "no-store"

    try:
        return load_project_scores(
            db,
            project_id=project_id,
            actor_user_id=session.user.id,
        )
    except ValueError:
        raise HTTPException(
            status_code=409,
            detail="Quality measurement evidence is inconsistent.",
            headers={"Cache-Control": "no-store"},
        ) from None
