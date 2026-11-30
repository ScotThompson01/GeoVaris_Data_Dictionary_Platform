"""Non-secret audit events for PostgreSQL profiling account approvals."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base


class PostgreSQLProfilingAccountAuditEvent(Base):
    """Record an account approval or revocation lifecycle event.

    Management services append events in the same transaction as
    the corresponding approval mutation. Events contain identifiers
    only and must not contain source credentials or source data.
    """

    __tablename__ = "postgresql_profiling_account_audit_events"

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('account.approved', 'account.revoked')",
            name="ck_pg_profile_account_audit_event_type",
        ),
        UniqueConstraint(
            "approval_id",
            "event_type",
            name="uq_pg_profile_account_audit_lifecycle",
        ),
        Index(
            "ix_pg_profile_account_audit_project",
            "project_id",
        ),
        Index(
            "ix_pg_profile_account_audit_actor",
            "actor_user_id",
        ),
        Index(
            "ix_pg_profile_account_audit_created",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        nullable=False,
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )

    actor_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )

    approval_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "postgresql_profiling_account_approvals.id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )

    event_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # ORM dependency ordering only; no additional database column.
    approval = relationship(
        "PostgreSQLProfilingAccountApprovalRecord",
        foreign_keys=[approval_id],
        cascade="",
    )
