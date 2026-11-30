"""Add PostgreSQL profiling account management permission and audit events.

Revision ID: 0029
Revises: 0028
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "0029"
down_revision: Union[str, None] = "0028"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add fail-closed authorization and non-secret lifecycle auditing."""

    op.add_column(
        "project_access",
        sa.Column(
            "can_manage_postgresql_profiling_accounts",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )

    op.create_table(
        "postgresql_profiling_account_audit_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "actor_user_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "approval_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "event_type",
            sa.String(length=50),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["approval_id"],
            ["postgresql_profiling_account_approvals.id"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "event_type IN ('account.approved', 'account.revoked')",
            name="ck_pg_profile_account_audit_event_type",
        ),
        sa.UniqueConstraint(
            "approval_id",
            "event_type",
            name="uq_pg_profile_account_audit_lifecycle",
        ),
    )

    op.create_index(
        "ix_pg_profile_account_audit_project",
        "postgresql_profiling_account_audit_events",
        ["project_id"],
        unique=False,
    )

    op.create_index(
        "ix_pg_profile_account_audit_actor",
        "postgresql_profiling_account_audit_events",
        ["actor_user_id"],
        unique=False,
    )

    op.create_index(
        "ix_pg_profile_account_audit_created",
        "postgresql_profiling_account_audit_events",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Remove account management authorization and lifecycle auditing.

    WARNING: Downgrading destroys account audit history and removes
    account management permission assignments. Preserve required
    governance records before any approved production downgrade.
    """

    op.drop_index(
        "ix_pg_profile_account_audit_created",
        table_name="postgresql_profiling_account_audit_events",
    )

    op.drop_index(
        "ix_pg_profile_account_audit_actor",
        table_name="postgresql_profiling_account_audit_events",
    )

    op.drop_index(
        "ix_pg_profile_account_audit_project",
        table_name="postgresql_profiling_account_audit_events",
    )

    op.drop_table(
        "postgresql_profiling_account_audit_events",
    )

    op.drop_column(
        "project_access",
        "can_manage_postgresql_profiling_accounts",
    )
