"""Create historical schema snapshots.

Revision ID: 0033
Revises: 0032
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "schema_snapshots",
        sa.Column(
            "scan_id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),
        sa.Column(
            "data_source_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "previous_scan_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
        sa.Column(
            "scope_id",
            sa.String(255),
            nullable=False,
        ),
        sa.Column(
            "format_version",
            sa.String(20),
            nullable=False,
        ),
        sa.Column(
            "snapshot_payload",
            sa.JSON(),
            nullable=False,
        ),
        sa.Column(
            "change_payload",
            sa.JSON(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "scan_id",
            "data_source_id",
            name="uq_schema_snapshot_scan_source",
        ),
        sa.ForeignKeyConstraint(
            ["scan_id", "data_source_id"],
            ["scans.id", "scans.data_source_id"],
            name="fk_schema_snapshot_scan_source",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["previous_scan_id", "data_source_id"],
            [
                "schema_snapshots.scan_id",
                "schema_snapshots.data_source_id",
            ],
            name="fk_schema_snapshot_previous_source",
            ondelete="RESTRICT",
        ),
    )

    op.create_index(
        "ix_schema_snapshots_source_scope",
        "schema_snapshots",
        ["data_source_id", "scope_id"],
    )


def downgrade() -> None:
    # Historical evidence must not be silently discarded.
    connection = op.get_bind()

    existing = connection.execute(
        sa.text(
            "SELECT EXISTS "
            "(SELECT 1 FROM schema_snapshots)"
        )
    ).scalar_one()

    if existing:
        raise RuntimeError(
            "Schema snapshot history must be preserved "
            "before downgrade."
        )

    op.drop_index(
        "ix_schema_snapshots_source_scope",
        table_name="schema_snapshots",
    )

    op.drop_table("schema_snapshots")
