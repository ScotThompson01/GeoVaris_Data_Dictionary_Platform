"""Trusted SQL Server connection registration adapter.

The caller must authorize access and load current registration
records within the platform transaction. This adapter performs
no database access and grants no authorization.
"""

from datetime import datetime

from app.models.data_source import DataSource
from app.models.sqlserver_connection_identity import (
    SQLServerConnectionIdentity,
)
from app.services.database_scope_verification import (
    DatabaseScopeVerificationError,
    RegisteredDatabaseScope,
    _valid_registration,
)


def build_sqlserver_registered_scope(
    source: DataSource,
    identity: SQLServerConnectionIdentity,
) -> RegisteredDatabaseScope:
    """Validate a current, verified SQL Server registration."""

    try:
        if (
            not isinstance(source, DataSource)
            or not isinstance(identity, SQLServerConnectionIdentity)
            or source.source_type != "sql_server"
            or source.connection_mode != "database"
            or source.is_active is not True
            or source.id != identity.data_source_id
            or identity.is_verified is not True
            or not isinstance(identity.verified_at, datetime)
            or identity.verified_at.utcoffset() is None
        ):
            raise ValueError

        registration = RegisteredDatabaseScope(
            project_id=source.project_id,
            data_source_id=source.id,
            source_type=source.source_type,
            connection_revision=identity.connection_revision,
            host=identity.host,
            port=identity.port,
            database_name=identity.database_name,
            trust_fingerprint=identity.verified_trust_sha256,
        )

        if (
            not _valid_registration(registration)
            or len(registration.host) > 253
            or len(registration.database_name) > 128
        ):
            raise ValueError

        return registration

    except Exception:
        raise DatabaseScopeVerificationError(
            "Trusted SQL Server registration is unavailable."
        ) from None
