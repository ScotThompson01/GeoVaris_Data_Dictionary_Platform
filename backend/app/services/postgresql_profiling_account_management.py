"""Internal management of trusted PostgreSQL profiling account approvals.

This service stages non-secret approval metadata only.

The caller must supply an authenticated actor and retain all acquired
locks through transaction completion. Authorization records, source
identities, and approval records must not have pending caller changes.

Approval and revocation stage mandatory lifecycle audit events in
the same caller-owned transaction. The caller must roll back after
any staging or persistence failure.

This module remains internal until authenticated-session revalidation,
permission administration, and production security requirements are
implemented and validated.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.models.postgresql_profiling_account_approval import (
    PostgreSQLProfilingAccountApprovalRecord,
)
from app.services.postgresql_profiling_account_approval import (
    PostgreSQLProfilingAccountApprovalError,
    validate_postgresql_profiling_account_username,
)
from app.services.postgresql_profiling_account_management_authorization import (
    PostgreSQLProfilingAccountManagementError,
    require_account_management_authority,
)


_MAX_CONNECTION_REVISION = 2147483647


def _valid_revision(value: object) -> bool:
    """Match the positive PostgreSQL integer revision domain."""
    return (
        type(value) is int
        and 1 <= value <= _MAX_CONNECTION_REVISION
    )


def _aware_timestamp(value: object) -> bool:
    """Require a timezone-aware metadata timestamp."""
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _require_clean_security_state(db: Session) -> None:
    """Reject pending security-sensitive changes before refreshing rows.

    The caller must use a trusted transaction without previously
    flushed security-sensitive mutations. This guard does not flush,
    commit, roll back, or discard pending ORM state.
    """
    from app.models.project import Project
    from app.models.project_access import ProjectAccess
    from app.models.user import User
    from app.models.postgresql_profiling_account_audit_event import (
        PostgreSQLProfilingAccountAuditEvent,
    )

    protected_types = (
        User,
        Project,
        ProjectAccess,
        DataSource,
        PostgreSQLConnectionIdentity,
        PostgreSQLProfilingAccountApprovalRecord,
        PostgreSQLProfilingAccountAuditEvent,
    )

    for collection in (db.new, db.dirty, db.deleted):
        for instance in collection:
            if isinstance(instance, protected_types):
                raise PostgreSQLProfilingAccountManagementError(
                    "Pending security metadata changes are not permitted."
                )


def create_postgresql_profiling_account_approval(
    *,
    db: Session,
    actor_user_id: UUID,
    project_id: UUID,
    data_source_id: UUID,
    expected_connection_revision: int,
    username: str,
) -> PostgreSQLProfilingAccountApprovalRecord:
    """Stage a new revision-bound account approval.

    Lock order:
        actor, project grant, source, connection identity, approval.

    Account management is independent of profiling execution admission.
    This function does not verify credentials, establish source access,
    authorize execution, flush, commit, or roll back.

    The returned record is pending persistence, not an execution token.
    A mandatory approval audit event is staged in the same transaction.
    The caller must roll back if staging or persistence fails.
    """
    if not isinstance(actor_user_id, UUID):
        raise PostgreSQLProfilingAccountManagementError(
            "Invalid account management actor identity."
        )

    if not isinstance(project_id, UUID):
        raise PostgreSQLProfilingAccountManagementError(
            "Invalid account management project identity."
        )

    if not isinstance(data_source_id, UUID):
        raise PostgreSQLProfilingAccountManagementError(
            "Invalid account management source identity."
        )

    if not _valid_revision(expected_connection_revision):
        raise PostgreSQLProfilingAccountManagementError(
            "Invalid expected connection revision."
        )

    try:
        username = validate_postgresql_profiling_account_username(
            username
        )
    except PostgreSQLProfilingAccountApprovalError:
        raise PostgreSQLProfilingAccountManagementError(
            "Invalid profiling account username."
        ) from None

    _require_clean_security_state(db)

    require_account_management_authority(
        db=db,
        actor_user_id=actor_user_id,
        project_id=project_id,
    )

    try:
        source = db.execute(
            select(DataSource)
            .where(
                DataSource.id == data_source_id,
                DataSource.project_id == project_id,
            )
            .execution_options(
                populate_existing=True,
                autoflush=False,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if (
            source is None
            or not isinstance(source.id, UUID)
            or source.id != data_source_id
            or not isinstance(source.project_id, UUID)
            or source.project_id != project_id
            or source.is_active is not True
            or source.source_type != "postgresql"
            or source.connection_mode != "database"
        ):
            raise PostgreSQLProfilingAccountManagementError(
                "An eligible PostgreSQL data source is required."
            )

        identity = db.execute(
            select(PostgreSQLConnectionIdentity)
            .where(
                PostgreSQLConnectionIdentity.data_source_id
                == data_source_id,
            )
            .execution_options(
                populate_existing=True,
                autoflush=False,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if (
            identity is None
            or not isinstance(identity.data_source_id, UUID)
            or identity.data_source_id != data_source_id
            or identity.is_verified is not True
            or not _aware_timestamp(identity.verified_at)
        ):
            raise PostgreSQLProfilingAccountManagementError(
                "A verified PostgreSQL connection is required."
            )

        if (
            not _valid_revision(identity.connection_revision)
            or identity.connection_revision
            != expected_connection_revision
        ):
            raise PostgreSQLProfilingAccountManagementError(
                "Connection revision is invalid or stale."
            )

        _require_current_approval_tls_evidence(identity)

        existing = db.execute(
            select(PostgreSQLProfilingAccountApprovalRecord)
            .where(
                PostgreSQLProfilingAccountApprovalRecord.data_source_id
                == data_source_id,
                PostgreSQLProfilingAccountApprovalRecord.connection_revision
                == expected_connection_revision,
                PostgreSQLProfilingAccountApprovalRecord.username
                == username,
                PostgreSQLProfilingAccountApprovalRecord.revoked_at.is_(
                    None
                ),
            )
            .execution_options(
                populate_existing=True,
                autoflush=False,
            )
            .with_for_update()
        ).scalar_one_or_none()

    except MultipleResultsFound:
        raise PostgreSQLProfilingAccountManagementError(
            "Account management metadata is ambiguous."
        ) from None

    if existing is not None:
        raise PostgreSQLProfilingAccountManagementError(
            "An active account approval already exists."
        )

    record = PostgreSQLProfilingAccountApprovalRecord(
        id=uuid4(),
        data_source_id=data_source_id,
        connection_revision=expected_connection_revision,
        username=username,
        approved_by_user_id=actor_user_id,
        revoked_at=None,
        revoked_by_user_id=None,
    )

    from app.models.postgresql_profiling_account_audit_event import (
        PostgreSQLProfilingAccountAuditEvent,
    )

    event = PostgreSQLProfilingAccountAuditEvent(
        id=uuid4(),
        project_id=project_id,
        actor_user_id=actor_user_id,
        approval_id=record.id,
        event_type="account.approved",
        approval=record,
    )

    # The caller must roll back if staging or persistence fails.
    db.add(record)
    db.add(event)

    return record


def revoke_postgresql_profiling_account_approval(
    *,
    db: Session,
    actor_user_id: UUID,
    project_id: UUID,
    data_source_id: UUID,
    approval_id: UUID,
) -> PostgreSQLProfilingAccountApprovalRecord:
    """Stage revocation of an existing trusted account approval.

    The caller must supply an authenticated actor and own the
    transaction. Authorization and metadata locks remain held
    until the caller commits or rolls back.

    Revocation is independent of profiling execution gates,
    source activity, connection verification and current revision.

    This internal operation does not flush or commit, contact
    the source database, accept credentials, or delete history.
    A mandatory revocation audit event is staged in the same transaction.
    The caller must roll back if staging or persistence fails.
    """
    from datetime import datetime, timezone

    if not all(
        isinstance(value, UUID)
        for value in (
            actor_user_id,
            project_id,
            data_source_id,
            approval_id,
        )
    ):
        raise PostgreSQLProfilingAccountManagementError(
            "Invalid approval management identifiers."
        )

    _require_clean_security_state(db)

    require_account_management_authority(
        db=db,
        actor_user_id=actor_user_id,
        project_id=project_id,
    )

    try:
        source = db.execute(
            select(DataSource)
            .where(
                DataSource.id == data_source_id,
                DataSource.project_id == project_id,
            )
            .execution_options(
                populate_existing=True,
                autoflush=False,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if (
            source is None
            or not isinstance(source.id, UUID)
            or source.id != data_source_id
            or not isinstance(source.project_id, UUID)
            or source.project_id != project_id
        ):
            raise PostgreSQLProfilingAccountManagementError(
                "Approval management source is unavailable."
            )

        identity = db.execute(
            select(PostgreSQLConnectionIdentity)
            .where(
                PostgreSQLConnectionIdentity.data_source_id
                == data_source_id,
            )
            .execution_options(
                populate_existing=True,
                autoflush=False,
            )
            .with_for_update()
        ).scalar_one_or_none()

        if (
            identity is None
            or not isinstance(identity.data_source_id, UUID)
            or identity.data_source_id != data_source_id
        ):
            raise PostgreSQLProfilingAccountManagementError(
                "Approval management identity is unavailable."
            )

        approval = db.execute(
            select(PostgreSQLProfilingAccountApprovalRecord)
            .where(
                PostgreSQLProfilingAccountApprovalRecord.id
                == approval_id,
                PostgreSQLProfilingAccountApprovalRecord.data_source_id
                == data_source_id,
            )
            .execution_options(
                populate_existing=True,
                autoflush=False,
            )
            .with_for_update()
        ).scalar_one_or_none()

    except MultipleResultsFound:
        raise PostgreSQLProfilingAccountManagementError(
            "Approval management metadata is ambiguous."
        ) from None

    if (
        approval is None
        or not isinstance(approval.id, UUID)
        or approval.id != approval_id
        or not isinstance(approval.data_source_id, UUID)
        or approval.data_source_id != data_source_id
    ):
        raise PostgreSQLProfilingAccountManagementError(
            "Approval record is unavailable."
        )

    if (
        type(approval.connection_revision) is not int
        or not 1 <= approval.connection_revision <= 2147483647
        or not isinstance(approval.approved_by_user_id, UUID)
    ):
        raise PostgreSQLProfilingAccountManagementError(
            "Approval history is invalid."
        )

    try:
        validate_postgresql_profiling_account_username(
            approval.username
        )
    except PostgreSQLProfilingAccountApprovalError:
        raise PostgreSQLProfilingAccountManagementError(
            "Approval history is invalid."
        ) from None

    approved_at = approval.approved_at

    if (
        not isinstance(approved_at, datetime)
        or approved_at.tzinfo is None
        or approved_at.utcoffset() is None
    ):
        raise PostgreSQLProfilingAccountManagementError(
            "Approval history is invalid."
        )

    if (
        approval.revoked_at is not None
        or approval.revoked_by_user_id is not None
    ):
        raise PostgreSQLProfilingAccountManagementError(
            "Approval is not active."
        )

    revoked_at = datetime.now(timezone.utc)

    if approved_at > revoked_at:
        raise PostgreSQLProfilingAccountManagementError(
            "Approval history is invalid."
        )

    from app.models.postgresql_profiling_account_audit_event import (
        PostgreSQLProfilingAccountAuditEvent,
    )

    event = PostgreSQLProfilingAccountAuditEvent(
        id=uuid4(),
        project_id=project_id,
        actor_user_id=actor_user_id,
        approval_id=approval.id,
        event_type="account.revoked",
    )

    # Stage the mandatory audit before mutating approval history.
    db.add(event)

    approval.revoked_by_user_id = actor_user_id
    approval.revoked_at = revoked_at

    return approval


def _require_current_approval_tls_evidence(identity) -> None:
    """Require current verified CA evidence before approving an account."""
    from app.core.config import settings
    from app.services.postgresql_tls_binding import PostgreSQLTLSBindingError
    from app.services.postgresql_tls_evidence import (
        capture_verified_postgresql_tls_binding,
    )

    try:
        capture_verified_postgresql_tls_binding(
            settings=settings,
            verified_ca_sha256=getattr(
                identity,
                "verified_ca_sha256",
                None,
            ),
        )
    except PostgreSQLTLSBindingError:
        raise PostgreSQLProfilingAccountManagementError(
            "Current PostgreSQL TLS verification is required."
        ) from None
