"""Create trusted file source registrations.

Revision ID: 0034
Revises: 0033
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "file_source_registrations",
        sa.Column(
            "data_source_id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),
        sa.Column(
            "registered_file_name",
            sa.String(255),
            nullable=False,
        ),
        sa.Column(
            "registration_revision",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["data_source_id"],
            ["data_sources.id"],
            name="fk_file_source_registration_source",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "registration_revision >= 1",
            name="ck_file_source_registration_revision_positive",
        ),
        sa.CheckConstraint(
            "length(registered_file_name) BETWEEN 1 AND 255",
            name="ck_file_source_registration_filename_length",
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()

    existing = connection.execute(
        sa.text(
            "SELECT EXISTS "
            "(SELECT 1 FROM file_source_registrations)"
        )
    ).scalar_one()

    if existing:
        raise RuntimeError(
            "File source registrations must be preserved "
            "before downgrade."
        )

    op.drop_table("file_source_registrations")
