"""Create trusted SQL Server connection registrations.

Revision ID: 0035
Revises: 0034
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sqlserver_connection_identities",
        sa.Column(
            "data_source_id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),
        sa.Column("host", sa.String(253), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column(
            "database_name", sa.String(128), nullable=False
        ),
        sa.Column(
            "connection_revision", sa.Integer(),
            nullable=False, server_default=sa.text("1"),
        ),
        sa.Column(
            "is_verified", sa.Boolean(),
            nullable=False, server_default=sa.false(),
        ),
        sa.Column(
            "verified_at",
            sa.DateTime(timezone=True), nullable=True,
        ),
        sa.Column(
            "verified_trust_sha256",
            sa.String(64), nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["data_source_id"], ["data_sources.id"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "port BETWEEN 1 AND 65535",
            name="ck_sqlserver_identity_port",
        ),
        sa.CheckConstraint(
            "connection_revision >= 1",
            name="ck_sqlserver_identity_revision",
        ),
        sa.CheckConstraint(
            "NOT is_verified OR "
            "(verified_at IS NOT NULL AND "
            "verified_trust_sha256 IS NOT NULL)",
            name="ck_sqlserver_identity_verification",
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()

    if connection.execute(sa.text(
        "SELECT EXISTS "
        "(SELECT 1 FROM sqlserver_connection_identities)"
    )).scalar_one():
        raise RuntimeError(
            "SQL Server registrations must be preserved "
            "before downgrade."
        )

    op.drop_table("sqlserver_connection_identities")
