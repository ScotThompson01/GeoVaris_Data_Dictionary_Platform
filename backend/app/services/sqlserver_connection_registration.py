"""Stage revision-controlled SQL Server destination registrations.

No source connections, credentials, verification or commits.
The caller owns the transaction and must roll back on failure.
"""

import re
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.source_object import SourceObject
from app.models.sqlserver_connection_identity import (
    SQLServerConnectionIdentity,
)
from app.services.project_authorization import (
    require_data_source_connection_manager,
)


def normalize_destination(
    host: str,
    port: int,
    database_name: str,
) -> tuple[str, int, str]:
    if (
        type(host) is not str
        or not 1 <= len(host) <= 253
        or not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?",
            host,
        )
        or any(
            not label
            or len(label) > 63
            or label.startswith("-")
            or label.endswith("-")
            for label in host.split(".")
        )
        or type(port) is not int
        or not 1 <= port <= 65535
        or type(database_name) is not str
        or not 1 <= len(database_name) <= 128
        or database_name != database_name.strip()
        or any(
            ord(c) < 32 or ord(c) == 127
            for c in database_name
        )
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid SQL Server destination.",
        )

    return host.lower(), port, database_name


def _require_unpopulated_source(
    db: Session,
    data_source_id: UUID,
) -> None:
    """Protect dictionary identity during destination registration.

    The caller must already hold the parent DataSource row lock.
    A populated source requires a separate registration or an
    explicitly controlled identity migration.
    """
    statement = (
        select(SourceObject.id)
        .where(SourceObject.data_source_id == data_source_id)
        .limit(1)
    )

    # Flush pending source-object changes when necessary.
    # Preserve the established single explicit flush for ordinary
    # destination registration with no pending source objects.
    pending_source_objects = any(
        isinstance(item, SourceObject)
        for collection in (db.new, db.dirty, db.deleted)
        for item in collection
    )

    if pending_source_objects:
        db.flush()

    for _object_id in db.scalars(statement):
        raise HTTPException(
            status_code=409,
            detail=(
                "The data source contains discovered metadata. "
                "Register a separate data source for this destination."
            ),
        )


def stage_sqlserver_connection_registration(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    host: str,
    port: int,
    database_name: str,
    expected_revision: int,
) -> SQLServerConnectionIdentity:
    """Register a destination without granting connection permission."""

    if (
        not isinstance(user_id, UUID)
        or not isinstance(data_source_id, UUID)
        or type(expected_revision) is not int
        or expected_revision < 0
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid registration request.",
        )

    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(
            status_code=503,
            detail="Registration locking is unavailable.",
        )

    source = db.scalar(
        select(DataSource)
        .where(DataSource.id == data_source_id)
        .with_for_update()
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
    )

    if source is None:
        raise HTTPException(
            status_code=404,
            detail="Data source not found.",
        )

    require_data_source_connection_manager(
        db,
        user_id=user_id,
        project_id=source.project_id,
    )

    if (
        source.source_type != "sql_server"
        or source.connection_mode != "database"
        or source.is_active is not True
    ):
        raise HTTPException(
            status_code=400,
            detail="Active SQL Server data source required.",
        )

    destination = normalize_destination(
        host, port, database_name
    )

    identity = db.get(
        SQLServerConnectionIdentity,
        source.id,
        populate_existing=True,
    )

    if identity is None:
        if expected_revision != 0:
            raise HTTPException(
                status_code=409,
                detail="Registration revision changed.",
            )

        _require_unpopulated_source(db, source.id)

        identity = SQLServerConnectionIdentity(
            data_source_id=source.id,
            host=destination[0],
            port=destination[1],
            database_name=destination[2],
            connection_revision=1,
            is_verified=False,
            verified_at=None,
            verified_trust_sha256=None,
        )

        db.add(identity)

    else:
        if identity.connection_revision != expected_revision:
            raise HTTPException(
                status_code=409,
                detail="Registration revision changed.",
            )

        current = (
            identity.host,
            identity.port,
            identity.database_name,
        )

        if destination != current:
            _require_unpopulated_source(db, source.id)

            (
                identity.host,
                identity.port,
                identity.database_name,
            ) = destination

            identity.connection_revision += 1
            identity.is_verified = False
            identity.verified_at = None
            identity.verified_trust_sha256 = None

    db.flush()
    return identity
