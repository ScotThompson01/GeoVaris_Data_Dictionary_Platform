"""Create PostgreSQL profiling account approvals.

Revision ID: 0028
Revises: 0027

The table contains non-secret, revision-bound approval metadata.
No existing database accounts are automatically approved.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the account approval persistence boundary."""
    op.create_table(
        "postgresql_profiling_account_approvals",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "data_source_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "connection_revision",
            sa.Integer(),
            nullable=False,
        ),
        sa.Column(
            "username",
            sa.Text(collation="C"),
            nullable=False,
        ),
        sa.Column(
            "approved_by_user_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "approved_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "revoked_by_user_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
        sa.Column(
            "revoked_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["data_source_id"],
            ["postgresql_connection_identities.data_source_id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_user_id"],
            ["users.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by_user_id"],
            ["users.id"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "connection_revision > 0",
            name="ck_pg_profile_account_revision",
        ),
        sa.CheckConstraint(
            "length(trim(username)) > 0",
            name="ck_pg_profile_account_username",
        ),
        sa.CheckConstraint(
            "octet_length(convert_to(username, 'UTF8')) <= 63",
            name="ck_pg_profile_account_username_bytes",
        ),
        sa.CheckConstraint(
            # Explicit Python whitespace inventory; independent of locale.
            "length(btrim(username, "
            "chr(9) || chr(10) || chr(11) || chr(12) || chr(13) || "
            "chr(28) || chr(29) || chr(30) || chr(31) || chr(32) || "
            "chr(133) || chr(160) || chr(5760) || "
            "chr(8192) || chr(8193) || chr(8194) || chr(8195) || "
            "chr(8196) || chr(8197) || chr(8198) || chr(8199) || "
            "chr(8200) || chr(8201) || chr(8202) || "
            "chr(8232) || chr(8233) || chr(8239) || "
            "chr(8287) || chr(12288))) > 0",
            name="ck_pg_profile_account_username_nonspace",
        ),
        sa.CheckConstraint(
            """
            (
                revoked_at IS NULL
                AND revoked_by_user_id IS NULL
            )
            OR
            (
                revoked_at IS NOT NULL
                AND revoked_by_user_id IS NOT NULL
                AND revoked_at >= approved_at
            )
            """,
            name="ck_pg_profile_account_revocation",
        ),
    )

    op.create_index(
        "uq_pg_profile_account_active",
        "postgresql_profiling_account_approvals",
        [
            "data_source_id",
            "connection_revision",
            "username",
        ],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    """Remove the account approval persistence boundary.

    This operation destroys approval history and must not be used
    against retained production approvals without explicit authorization.
    """
    op.drop_index(
        "uq_pg_profile_account_active",
        table_name="postgresql_profiling_account_approvals",
    )

    op.drop_table(
        "postgresql_profiling_account_approvals",
    )
