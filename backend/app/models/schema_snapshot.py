"""Historical technical metadata snapshots."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
    Index,
    JSON,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as SQLUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class SchemaSnapshotRecord(Base):
    __tablename__ = "schema_snapshots"

    __table_args__ = (
        UniqueConstraint(
            "scan_id",
            "data_source_id",
            name="uq_schema_snapshot_scan_source",
        ),
        ForeignKeyConstraint(
            ["scan_id", "data_source_id"],
            ["scans.id", "scans.data_source_id"],
            name="fk_schema_snapshot_scan_source",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["previous_scan_id", "data_source_id"],
            [
                "schema_snapshots.scan_id",
                "schema_snapshots.data_source_id",
            ],
            name="fk_schema_snapshot_previous_source",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_schema_snapshots_source_scope",
            "data_source_id",
            "scope_id",
        ),
    )

    scan_id: Mapped[UUID] = mapped_column(
        SQLUUID(as_uuid=True),
        primary_key=True,
    )

    data_source_id: Mapped[UUID] = mapped_column(
        SQLUUID(as_uuid=True),
        nullable=False,
    )

    previous_scan_id: Mapped[UUID | None] = mapped_column(
        SQLUUID(as_uuid=True),
        nullable=True,
    )

    scope_id: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    format_version: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )

    snapshot_payload: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
    )

    change_payload: Mapped[list] = mapped_column(
        JSON,
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
