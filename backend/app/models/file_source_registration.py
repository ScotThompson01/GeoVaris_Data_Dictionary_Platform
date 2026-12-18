"""Trusted, non-secret file source registration."""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    func,
    true,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base


class FileSourceRegistration(Base):
    """Approved filename associated with a registered data source.

    Registration does not prove file availability, metadata
    completeness, or eligibility for historical snapshots.
    """

    __tablename__ = "file_source_registrations"

    __table_args__ = (
        CheckConstraint(
            "registration_revision >= 1",
            name="ck_file_source_registration_revision_positive",
        ),
        CheckConstraint(
            "length(registered_file_name) BETWEEN 1 AND 255",
            name="ck_file_source_registration_filename_length",
        ),
    )

    data_source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("data_sources.id", ondelete="RESTRICT"),
        primary_key=True,
    )

    registered_file_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    registration_revision: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default="1",
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=true(),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    data_source = relationship("DataSource")
