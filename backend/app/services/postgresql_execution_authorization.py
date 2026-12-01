"""Authorize registered PostgreSQL connections for Data Quality execution.

This module does not connect to client databases or persist credentials.
"""

from app.models.postgresql_connection_identity import PostgreSQLConnectionIdentity
from app.services.postgresql_tls_binding import PostgreSQLTLSBinding
from app.services.postgresql_tls_evidence import (
    capture_verified_postgresql_tls_binding,
    revalidate_postgresql_tls_snapshot,
    revalidate_postgresql_tls_evidence,
)


class PostgreSQLExecutionAuthorizationError(ValueError):
    """The registered PostgreSQL connection is not eligible for execution."""


def authorize_postgresql_execution_connection(
    db,
    *,
    data_source_id,
    username,
):
    """Require an existing, verified connection before execution."""
    identity = db.get(PostgreSQLConnectionIdentity, data_source_id)

    if identity is None:
        raise PostgreSQLExecutionAuthorizationError(
            "Registered PostgreSQL connection not found."
        )

    if identity.is_verified is not True or identity.verified_at is None:
        raise PostgreSQLExecutionAuthorizationError(
            "PostgreSQL connection verification is required before execution."
        )

    from app.core.config import settings
    from app.services.postgresql_verification_policy import (
        require_postgresql_verification_configuration,
    )

    require_postgresql_verification_configuration(settings)

    from app.services.postgresql_verification_policy import (
        require_approved_postgresql_destination,
    )

    require_approved_postgresql_destination(
        host=identity.host,
        port=identity.port,
        allowed_destinations=settings.postgresql_verification_allowed_destinations,
    )

    tls_binding = capture_verified_postgresql_tls_binding(
        settings=settings,
        verified_ca_sha256=identity.verified_ca_sha256,
    )

    from app.services.postgresql_verification_policy import (
        resolve_approved_postgresql_ip,
    )

    approved_ip = resolve_approved_postgresql_ip(
        host=identity.host,
        port=identity.port,
        allowed_networks=settings.postgresql_verification_allowed_ip_networks,
    )

    from app.connectors.database.base import DatabaseConnectionConfig

    return PostgreSQLExecutionConnectionSnapshot(
        config=DatabaseConnectionConfig(
            host=identity.host,
            port=identity.port,
            database=identity.database_name,
            username=username,
            ssl_mode="verify-full",
            host_address=approved_ip,
        ),
        connection_revision=identity.connection_revision,
        tls_binding=tls_binding,
    )


def _lock_and_validate_postgresql_execution_identity(
    db,
    *,
    data_source_id,
    expected_host,
    expected_port,
    expected_database,
    expected_revision,
):
    """Recheck the registered connection under a row lock before recording results."""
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

    if current_identity is None:
        raise PostgreSQLExecutionAuthorizationError(
            "Registered PostgreSQL connection changed or was removed."
        )

    if (
        current_identity.data_source_id != data_source_id
        or current_identity.host != expected_host
        or current_identity.port != expected_port
        or current_identity.database_name != expected_database
        or current_identity.connection_revision != expected_revision
    ):
        raise PostgreSQLExecutionAuthorizationError(
            "Registered PostgreSQL connection changed during execution."
        )

    if (
        current_identity.is_verified is not True
        or current_identity.verified_at is None
    ):
        raise PostgreSQLExecutionAuthorizationError(
            "PostgreSQL connection verification was revoked."
        )

    return current_identity


def revalidate_postgresql_execution_connection(
    db,
    *,
    data_source_id,
    expected_host,
    expected_port,
    expected_database,
    expected_revision,
    expected_tls_binding: PostgreSQLTLSBinding,
):
    """Revalidate the original immutable execution TLS snapshot."""
    from app.core.config import settings
    from app.services.postgresql_verification_policy import (
        require_postgresql_verification_configuration,
    )

    current_identity = _lock_and_validate_postgresql_execution_identity(
        db,
        data_source_id=data_source_id,
        expected_host=expected_host,
        expected_port=expected_port,
        expected_database=expected_database,
        expected_revision=expected_revision,
    )

    require_postgresql_verification_configuration(settings)

    revalidate_postgresql_tls_snapshot(
        settings=settings,
        verified_ca_sha256=current_identity.verified_ca_sha256,
        expected_tls_binding=expected_tls_binding,
    )

    return current_identity


def revalidate_postgresql_execution_connection_evidence(
    db,
    *,
    data_source_id,
    expected_host,
    expected_port,
    expected_database,
    expected_revision,
    authorized_ca_sha256,
):
    """Check current trust against persisted authorization evidence.

    This is not runtime admission or historical connection proof.
    """
    from app.core.config import settings
    from app.services.postgresql_verification_policy import (
        require_postgresql_verification_configuration,
    )

    current_identity = _lock_and_validate_postgresql_execution_identity(
        db,
        data_source_id=data_source_id,
        expected_host=expected_host,
        expected_port=expected_port,
        expected_database=expected_database,
        expected_revision=expected_revision,
    )

    require_postgresql_verification_configuration(settings)

    revalidate_postgresql_tls_evidence(
        settings=settings,
        verified_ca_sha256=current_identity.verified_ca_sha256,
        authorized_ca_sha256=authorized_ca_sha256,
    )

    return current_identity


from dataclasses import dataclass

from app.connectors.database.base import DatabaseConnectionConfig


@dataclass(frozen=True)
class PostgreSQLExecutionConnectionSnapshot:
    """Immutable authorization result for a registered PostgreSQL connection."""

    config: DatabaseConnectionConfig
    connection_revision: int
    tls_binding: PostgreSQLTLSBinding

    @property
    def host(self):
        return self.config.host

    @property
    def port(self):
        return self.config.port

    @property
    def database(self):
        return self.config.database

    @property
    def username(self):
        return self.config.username

    @property
    def ssl_mode(self):
        return self.config.ssl_mode

    @property
    def host_address(self):
        return self.config.host_address
