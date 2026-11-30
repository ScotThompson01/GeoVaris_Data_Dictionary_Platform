"""Internal PostgreSQL profiling account management authorization.

This boundary validates an already authenticated application actor
against current, explicit project permission.

The caller owns the transaction and must retain the acquired locks
through the authorized management operation. The caller must not
supply pending changes to authorization records.

This service does not authenticate sessions, authorize a data source,
approve accounts, accept credentials, or authorize profiling execution.
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.project_access import ProjectAccess
from app.models.user import User


class PostgreSQLProfilingAccountManagementError(ValueError):
    """Account management authorization or validation was denied."""


def require_account_management_authority(
    *,
    db: Session,
    actor_user_id: UUID,
    project_id: UUID,
) -> None:
    """Require explicit current project permission under row locks.

    Lock order is user followed by project access grant.

    Installation administrator status does not bypass the dedicated
    project permission.

    This function does not flush, commit, roll back, or mutate records.
    Authorization is valid only within the caller's current transaction.
    """
    if not isinstance(actor_user_id, UUID):
        raise PostgreSQLProfilingAccountManagementError(
            "Invalid account management actor identity."
        )

    if not isinstance(project_id, UUID):
        raise PostgreSQLProfilingAccountManagementError(
            "Invalid account management project identity."
        )

    actor = db.scalar(
        select(User)
        .where(User.id == actor_user_id)
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
        .with_for_update()
    )

    if (
        actor is None
        or not isinstance(actor.id, UUID)
        or actor.id != actor_user_id
        or actor.is_active is not True
    ):
        raise PostgreSQLProfilingAccountManagementError(
            "Active account management actor required."
        )

    grant = db.scalar(
        select(ProjectAccess)
        .where(
            ProjectAccess.user_id == actor_user_id,
            ProjectAccess.project_id == project_id,
        )
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
        .with_for_update()
    )

    if (
        grant is None
        or not isinstance(grant.user_id, UUID)
        or grant.user_id != actor_user_id
        or not isinstance(grant.project_id, UUID)
        or grant.project_id != project_id
        or grant.can_manage_postgresql_profiling_accounts is not True
    ):
        raise PostgreSQLProfilingAccountManagementError(
            "Explicit account management permission required."
        )
