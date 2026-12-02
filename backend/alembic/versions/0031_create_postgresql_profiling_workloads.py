"""Create durable PostgreSQL profiling workload ownership.

Revision ID: 0031
Revises: 0030

This migration does not enable runtime profiling.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_pg_workload_scan_source_identity",
        "scans",
        ["id", "data_source_id"],
    )

    op.create_table(
        "postgresql_profiling_workloads",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),
        *[
            sa.Column(name, postgresql.UUID(as_uuid=True), nullable=False)
            for name in (
                "project_id",
                "data_source_id",
                "scan_id",
                "source_object_id",
                "data_field_id",
                "actor_user_id",
            )
        ],
        sa.Column(
            "ownership_state",
            sa.String(30),
            nullable=False,
            server_default="reserved",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "released_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("release_reason", sa.String(1000), nullable=True),
        sa.Column(
            "release_evidence_reference",
            sa.String(1000),
            nullable=True,
        ),
        sa.ForeignKeyConstraint(
            ["data_source_id", "project_id"],
            ["data_sources.id", "data_sources.project_id"],
            name="fk_pg_workload_source_project",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["scan_id", "data_source_id"],
            ["scans.id", "scans.data_source_id"],
            name="fk_pg_workload_scan_source",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_object_id", "data_source_id"],
            ["source_objects.id", "source_objects.data_source_id"],
            name="fk_pg_workload_object_source",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["data_field_id", "source_object_id"],
            ["data_fields.id", "data_fields.source_object_id"],
            name="fk_pg_workload_field_object",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name="fk_pg_workload_actor",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "ownership_state IN ('reserved', 'unresolved', 'released')",
            name="ck_pg_workload_state",
        ),
        sa.CheckConstraint(
            """
            (
                ownership_state IN ('reserved', 'unresolved')
                AND released_at IS NULL
                AND release_reason IS NULL
                AND release_evidence_reference IS NULL
            )
            OR
            (
                ownership_state = 'released'
                AND released_at IS NOT NULL
                AND released_at >= created_at
                AND NULLIF(BTRIM(release_reason), '') IS NOT NULL
                AND NULLIF(BTRIM(release_evidence_reference), '') IS NOT NULL
            )
            """,
            name="ck_pg_workload_release",
        ),
    )

    op.create_index(
        "uq_pg_workload_active_field",
        "postgresql_profiling_workloads",
        ["data_field_id"],
        unique=True,
        postgresql_where=sa.text(
            "ownership_state IN ('reserved', 'unresolved')"
        ),
    )
    op.create_index(
        "uq_pg_workload_scan_field",
        "postgresql_profiling_workloads",
        ["scan_id", "data_field_id"],
        unique=True,
    )
    op.create_index(
        "ix_pg_workload_source_state",
        "postgresql_profiling_workloads",
        ["data_source_id", "ownership_state"],
    )


def downgrade() -> None:
    # Preserve all workload history, including released workloads.
    connection = op.get_bind()
    exists = connection.scalar(
        sa.text(
            "SELECT EXISTS "
            "(SELECT 1 FROM postgresql_profiling_workloads)"
        )
    )
    if exists:
        raise RuntimeError(
            "Cannot downgrade while profiling workload history exists."
        )

    op.drop_table("postgresql_profiling_workloads")
    op.drop_constraint(
        "uq_pg_workload_scan_source_identity",
        "scans",
        type_="unique",
    )
