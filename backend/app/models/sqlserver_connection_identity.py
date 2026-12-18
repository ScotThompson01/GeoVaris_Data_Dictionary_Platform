"""Non-secret SQL Server destination registration."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean, CheckConstraint, DateTime,
    ForeignKey, Integer, String, false, func,
)
from sqlalchemy.dialects.postgresql import UUID as SQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base


class SQLServerConnectionIdentity(Base):
    __tablename__ = "sqlserver_connection_identities"

    __table_args__ = (
        CheckConstraint(
            "port BETWEEN 1 AND 65535",
            name="ck_sqlserver_identity_port",
        ),
        CheckConstraint(
            "connection_revision >= 1",
            name="ck_sqlserver_identity_revision",
        ),
        CheckConstraint(
            "NOT is_verified OR "
            "(verified_at IS NOT NULL AND "
            "verified_trust_sha256 IS NOT NULL)",
            name="ck_sqlserver_identity_verification",
        ),
    )

    data_source_id: Mapped[UUID] = mapped_column(
        SQLUUID(as_uuid=True),
        ForeignKey("data_sources.id", ondelete="RESTRICT"),
        primary_key=True,
    )

    host: Mapped[str] = mapped_column(
        String(253), nullable=False
    )

    port: Mapped[int] = mapped_column(
        Integer, nullable=False
    )

    database_name: Mapped[str] = mapped_column(
        String(128), nullable=False
    )

    connection_revision: Mapped[int] = mapped_column(
        Integer, nullable=False,
        default=1, server_default="1",
    )

    is_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False,
        default=False, server_default=false(),
    )

    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    verified_trust_sha256: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False, server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    data_source = relationship("DataSource")
