"""Verify registered PostgreSQL destinations without persisting credentials."""

from datetime import datetime, timezone
import uuid

from sqlalchemy.orm import Session

from app.connectors.database.base import DatabaseConnectionConfig
from app.core.config import settings
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBindingError,
    capture_postgresql_tls_binding,
)
from app.services.postgresql_verification_policy import (
    require_approved_postgresql_destination,
    require_postgresql_verification_configuration,
    resolve_approved_postgresql_ip,
)
from app.connectors.database.postgresql_connector import PostgreSQLConnector
from app.models.postgresql_connection_identity import PostgreSQLConnectionIdentity


class PostgreSQLConnectionIdentityNotRegisteredError(ValueError):
    """The requested PostgreSQL connection identity is not registered."""


class PostgreSQLConnectionDestinationChangedError(ValueError):
    """The registered destination changed during verification."""


def verify_postgresql_connection(
    db: Session,
    *,
    data_source_id: uuid.UUID,
    username: str,
    password: str | None,
    connect_timeout_seconds: int = 10,
) -> PostgreSQLConnectionIdentity:
    """Validate a registered destination and record successful verification."""
    # Snapshot the destination without holding a row lock during network I/O.
    identity = db.get(PostgreSQLConnectionIdentity, data_source_id)

    if identity is None:
        db.rollback()
        raise PostgreSQLConnectionIdentityNotRegisteredError(
            "PostgreSQL connection identity not registered."
        )

    destination = (
        identity.host,
        identity.port,
        identity.database_name,
    )
    connection_revision = identity.connection_revision

    # End the read transaction before connecting to the client database.
    db.rollback()

    config = DatabaseConnectionConfig(
        host=destination[0],
        port=destination[1],
        database=destination[2],
        username=username,
        ssl_mode="verify-full",
        connect_timeout_seconds=connect_timeout_seconds,
    )

    # Reject unauthorized destinations before attempting network access.
    require_postgresql_verification_configuration(settings)
    require_approved_postgresql_destination(
        host=destination[0],
        port=destination[1],
        allowed_destinations=(
            settings.postgresql_verification_allowed_destinations
        ),
    )

    # Bind verification to the exact configured CA contents.
    tls_binding = capture_postgresql_tls_binding(
        settings=settings,
    )

    # Resolve once and authorize every returned destination IP.
    approved_ip = resolve_approved_postgresql_ip(
        host=destination[0],
        port=destination[1],
        allowed_networks=(
            settings.postgresql_verification_allowed_ip_networks
        ),
    )

    # Pin the approved IP while retaining the hostname for TLS verify-full.
    from dataclasses import replace

    config = replace(config, host_address=approved_ip)

    # The protected connector owns the private CA and driver lifecycle.
    PostgreSQLConnector().validate_connection(
        config,
        password=password,
        tls_binding=tls_binding,
    )

    # Lock and recheck the destination before recording verification.
    try:
        current_identity = (
            db.query(PostgreSQLConnectionIdentity)
            .filter(
                PostgreSQLConnectionIdentity.data_source_id == data_source_id
            )
            .execution_options(
                populate_existing=True,
                autoflush=False,
            )
            .with_for_update()
            .one_or_none()
        )

        if current_identity is None or (
            current_identity.host,
            current_identity.port,
            current_identity.database_name,
        ) != destination or (
            current_identity.connection_revision != connection_revision
        ):
            raise PostgreSQLConnectionDestinationChangedError(
                "Registered PostgreSQL destination changed during verification."
            )

        # Do not record verification against a changed trust configuration.
        current_tls_binding = capture_postgresql_tls_binding(
            settings=settings,
        )

        if current_tls_binding != tls_binding:
            raise PostgreSQLTLSBindingError(
                "Trusted PostgreSQL TLS configuration changed during verification."
            )

        # Invalidate revision-bound approvals when previously verified
        # trust changes, including legacy verification without evidence.
        if (
            current_identity.is_verified is True
            and current_identity.verified_ca_sha256
            != tls_binding.ca_sha256
        ):
            current_identity.connection_revision += 1

        current_identity.verified_ca_sha256 = tls_binding.ca_sha256
        current_identity.is_verified = True
        current_identity.verified_at = datetime.now(timezone.utc)

        db.commit()
        db.refresh(current_identity)
        return current_identity
    except Exception:
        db.rollback()
        raise
