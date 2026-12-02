"""Create durable PostgreSQL profiling session evidence.

Revision ID: 0032
Revises: 0031

Metadata only. Does not activate profiling or recovery.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "postgresql_profiling_session_evidence",
        sa.Column(
            "workload_id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),
        sa.Column(
            "connection_revision",
            sa.Integer(),
            nullable=False,
        ),
        sa.Column(
            "source_host", sa.String(255), nullable=False
        ),
        sa.Column(
            "source_port", sa.Integer(), nullable=False
        ),
        sa.Column(
            "source_database", sa.String(255), nullable=False
        ),
        sa.Column(
            "source_ip", sa.String(45), nullable=False
        ),
        sa.Column(
            "source_username", sa.String(255), nullable=False
        ),
        sa.Column(
            "ca_sha256", sa.String(64), nullable=False
        ),
        sa.Column(
            "server_system_identifier",
            sa.String(20),
            nullable=False,
        ),
        sa.Column(
            "backend_pid", sa.Integer(), nullable=False
        ),
        sa.Column(
            "backend_started_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "server_started_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["workload_id"],
            ["postgresql_profiling_workloads.id"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "connection_revision > 0",
            name="ck_pg_profile_session_revision",
        ),
        sa.CheckConstraint(
            "source_port BETWEEN 1 AND 65535",
            name="ck_pg_profile_session_port",
        ),
        sa.CheckConstraint(
            "backend_pid > 0",
            name="ck_pg_profile_session_pid",
        ),
        sa.CheckConstraint(
            "ca_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_pg_profile_session_ca",
        ),
        sa.CheckConstraint(
            "server_system_identifier ~ '^[0-9]{1,20}$'",
            name="ck_pg_profile_session_server",
        ),
        sa.CheckConstraint(
            """
            NULLIF(BTRIM(source_host), '') IS NOT NULL
            AND NULLIF(BTRIM(source_database), '') IS NOT NULL
            AND NULLIF(BTRIM(source_ip), '') IS NOT NULL
            AND NULLIF(BTRIM(source_username), '') IS NOT NULL
            """,
            name="ck_pg_profile_session_destination",
        ),
    )


def downgrade() -> None:
    exists = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM "
            "postgresql_profiling_session_evidence)"
        )
    )

    if exists:
        raise RuntimeError(
            "Cannot downgrade while profiling session evidence exists."
        )

    op.drop_table("postgresql_profiling_session_evidence")
