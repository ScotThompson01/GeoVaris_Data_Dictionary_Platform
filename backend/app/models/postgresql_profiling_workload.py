"""Durable metadata-only PostgreSQL profiling workload ownership."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class PostgreSQLProfilingWorkload(Base):
    __tablename__ = "postgresql_profiling_workloads"

    __table_args__ = (
        ForeignKeyConstraint(
            ["data_source_id", "project_id"],
            ["data_sources.id", "data_sources.project_id"],
            name="fk_pg_workload_source_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["scan_id", "data_source_id"],
            ["scans.id", "scans.data_source_id"],
            name="fk_pg_workload_scan_source",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["source_object_id", "data_source_id"],
            ["source_objects.id", "source_objects.data_source_id"],
            name="fk_pg_workload_object_source",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["data_field_id", "source_object_id"],
            ["data_fields.id", "data_fields.source_object_id"],
            name="fk_pg_workload_field_object",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name="fk_pg_workload_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "ownership_state IN ('reserved', 'unresolved', 'released')",
            name="ck_pg_workload_state",
        ),
        CheckConstraint(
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
        Index(
            "uq_pg_workload_active_field",
            "data_field_id",
            unique=True,
            postgresql_where=text(
                "ownership_state IN ('reserved', 'unresolved')"
            ),
        ),
        Index(
            "uq_pg_workload_scan_field",
            "scan_id",
            "data_field_id",
            unique=True,
        ),
        Index(
            "ix_pg_workload_source_state",
            "data_source_id",
            "ownership_state",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid4
    )
    project_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False
    )
    data_source_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False
    )
    scan_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False
    )
    source_object_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False
    )
    data_field_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False
    )
    actor_user_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False
    )
    ownership_state: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default="reserved"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    release_reason: Mapped[str | None] = mapped_column(
        String(1000), nullable=True
    )
    release_evidence_reference: Mapped[str | None] = mapped_column(
        String(1000), nullable=True
    )
