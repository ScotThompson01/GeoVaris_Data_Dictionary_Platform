"""Durable, non-secret PostgreSQL profiling session evidence.

A session record must be committed before source measurement.
This model does not authorize measurement or capacity release.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class PostgreSQLProfilingSessionEvidence(Base):
    __tablename__ = "postgresql_profiling_session_evidence"

    __table_args__ = (
        CheckConstraint(
            "connection_revision > 0",
            name="ck_pg_profile_session_revision",
        ),
        CheckConstraint(
            "source_port BETWEEN 1 AND 65535",
            name="ck_pg_profile_session_port",
        ),
        CheckConstraint(
            "backend_pid > 0",
            name="ck_pg_profile_session_pid",
        ),
        CheckConstraint(
            "ca_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_pg_profile_session_ca",
        ),
        CheckConstraint(
            "server_system_identifier ~ '^[0-9]{1,20}$'",
            name="ck_pg_profile_session_server",
        ),
        CheckConstraint(
            """
            NULLIF(BTRIM(source_host), '') IS NOT NULL
            AND NULLIF(BTRIM(source_database), '') IS NOT NULL
            AND NULLIF(BTRIM(source_ip), '') IS NOT NULL
            AND NULLIF(BTRIM(source_username), '') IS NOT NULL
            """,
            name="ck_pg_profile_session_destination",
        ),
    )

    workload_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey(
            "postgresql_profiling_workloads.id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )

    connection_revision: Mapped[int] = mapped_column(
        Integer, nullable=False
    )

    source_host: Mapped[str] = mapped_column(
        String(255), nullable=False
    )

    source_port: Mapped[int] = mapped_column(
        Integer, nullable=False
    )

    source_database: Mapped[str] = mapped_column(
        String(255), nullable=False
    )

    source_ip: Mapped[str] = mapped_column(
        String(45), nullable=False
    )

    source_username: Mapped[str] = mapped_column(
        String(255), nullable=False
    )

    ca_sha256: Mapped[str] = mapped_column(
        String(64), nullable=False
    )

    server_system_identifier: Mapped[str] = mapped_column(
        String(20), nullable=False
    )

    backend_pid: Mapped[int] = mapped_column(
        Integer, nullable=False
    )

    backend_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    server_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
