"""Protected PostgreSQL metadata discovery.

Uses one TLS-protected source connection and one read-only
repeatable-read transaction.

Returns internal discovery evidence only. Does not persist
metadata, commit platform transactions or activate history.
"""

from dataclasses import dataclass, field
from ipaddress import ip_address
from uuid import UUID

import psycopg
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.connectors.base import DiscoveredObject
from app.connectors.database.base import DatabaseConnectionConfig
from app.connectors.database.postgresql_connector import (
    PostgreSQLConnector,
)
from app.connectors.database.postgresql_protected_connection import (
    protected_postgresql_connection_options,
)
from app.core.config import settings
from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.services.database_scope_verification import (
    RegisteredDatabaseScope,
    build_postgresql_registered_scope,
)
from app.services.postgresql_tls_binding import (
    capture_postgresql_tls_binding,
)
from app.services.postgresql_verification_policy import (
    require_approved_postgresql_destination,
    require_postgresql_verification_configuration,
    resolve_approved_postgresql_ip,
)
from app.services.project_authorization import (
    require_data_source_connection_manager,
)


class ProtectedDiscoveryError(ValueError):
    """Protected PostgreSQL discovery could not be completed."""


@dataclass(frozen=True)
class PostgreSQLDiscoveryObservation:
    registration: RegisteredDatabaseScope = field(repr=False)
    principal: str = field(repr=False)
    server_identity: str = field(repr=False)
    database_identity: str = field(repr=False)
    server_ip: str = field(repr=False)
    objects: tuple[DiscoveredObject, ...] = field(repr=False)
    visible_schemas: tuple[str, ...] | None = field(
        default=None,
        repr=False,
    )

    # A successful observation is not permission-completeness evidence.
    history_eligible: bool = field(default=False, init=False)


def _read_session_identity(cursor, config):
    cursor.execute(
        """
        SELECT
            current_database(),
            current_user,
            session_user,
            pg_catalog.host(inet_server_addr()),
            inet_server_port(),
            (
                SELECT system_identifier::text
                FROM pg_catalog.pg_control_system()
            ),
            (
                SELECT oid::text
                FROM pg_catalog.pg_database
                WHERE datname = current_database()
            ),
            current_setting('transaction_read_only'),
            current_setting('transaction_isolation')
        """
    )

    result = cursor.fetchone()

    if result is None or len(result) != 9:
        raise ProtectedDiscoveryError(
            "Database identity evidence unavailable."
        )

    (
        database,
        principal,
        session_principal,
        address,
        port,
        server_identity,
        database_identity,
        read_only,
        isolation,
    ) = result

    if (
        database != config.database
        or principal != config.username
        or session_principal != config.username
        or ip_address(address) != ip_address(config.host_address)
        or port != config.port
        or read_only != "on"
        or isolation != "repeatable read"
        or type(server_identity) is not str
        or not server_identity.isascii()
        or not server_identity.isdigit()
        or not 1 <= len(server_identity) <= 20
        or int(server_identity) <= 0
        or type(database_identity) is not str
        or not database_identity.isascii()
        or not database_identity.isdigit()
        or not 1 <= int(database_identity) <= 4294967295
    ):
        raise ProtectedDiscoveryError(
            "Protected database identity did not match."
        )

    return (
        principal,
        server_identity,
        database_identity,
        str(ip_address(address)),
    )


def _discover_visible_schemas(cursor) -> tuple[str, ...]:
    """Capture the visible schema inventory in the source transaction."""

    cursor.execute(
        """
        SELECT n.nspname
        FROM pg_catalog.pg_namespace AS n
        WHERE n.nspname NOT IN (
            'pg_catalog', 'information_schema'
        )
          AND n.nspname NOT LIKE 'pg_toast%'
          AND n.nspname NOT LIKE 'pg_temp_%'
          AND pg_catalog.has_schema_privilege(
              n.oid, 'USAGE'
          )
        ORDER BY n.nspname
        LIMIT 10001
        """
    )

    rows = cursor.fetchall()

    if len(rows) > 10000:
        raise ProtectedDiscoveryError(
            "Metadata schema limit exceeded."
        )

    schemas = tuple(row[0] for row in rows)

    if (
        any(type(name) is not str or not name for name in schemas)
        or len(set(schemas)) != len(schemas)
    ):
        raise ProtectedDiscoveryError(
            "Invalid schema visibility evidence."
        )

    return schemas


def _discover_metadata(cursor):
    """Discover metadata through the already verified session."""

    cursor.execute(
        """
        SELECT
            n.nspname,
            c.relname,
            CASE c.relkind
                WHEN 'r' THEN 'table'
                WHEN 'p' THEN 'table'
                WHEN 'v' THEN 'view'
                WHEN 'm' THEN 'materialized_view'
            END
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS n
            ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'v', 'm')
          AND n.nspname NOT IN (
              'pg_catalog', 'information_schema'
          )
          AND n.nspname NOT LIKE 'pg_toast%'
          AND n.nspname NOT LIKE 'pg_temp_%'
          AND pg_catalog.has_schema_privilege(
              n.oid, 'USAGE'
          )
        ORDER BY n.nspname, c.relname
        LIMIT 10001
        """
    )

    rows = cursor.fetchall()

    if len(rows) > 10000:
        raise ProtectedDiscoveryError(
            "Metadata object limit exceeded."
        )

    connector = PostgreSQLConnector()
    objects = []
    field_count = 0

    for schema_name, object_name, object_type in rows:
        fields = connector._discover_fields(
            cursor=cursor,
            schema_name=schema_name,
            object_name=object_name,
        )

        field_count += len(fields)

        if field_count > 250000:
            raise ProtectedDiscoveryError(
                "Metadata field limit exceeded."
            )

        objects.append(
            DiscoveredObject(
                object_type=object_type,
                object_name=object_name,
                native_name=f"{schema_name}.{object_name}",
                schema_name=schema_name,
                row_count=None,
                fields=fields,
            )
        )

    return tuple(objects)


def observe_protected_postgresql(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    username: str,
    password: SecretStr,
    connect_timeout_seconds: int = 10,
    statement_timeout_ms: int = 30000,
    capture_visible_schemas: bool = False,
) -> PostgreSQLDiscoveryObservation:
    """Observe registered metadata without activating history.

    Caller must own a clean platform transaction and roll back
    on failure. Locks remain held until the caller ends it.
    """

    if (
        not isinstance(user_id, UUID)
        or not isinstance(data_source_id, UUID)
        or type(username) is not str
        or not 1 <= len(username) <= 255
        or username != username.strip()
        or any(ord(c) < 32 or ord(c) == 127 for c in username)
        or type(password) is not SecretStr
        or len(password) == 0
        or type(connect_timeout_seconds) is not int
        or not 1 <= connect_timeout_seconds <= 60
        or type(statement_timeout_ms) is not int
        or not 1 <= statement_timeout_ms <= 300000
        or type(capture_visible_schemas) is not bool
    ):
        raise ProtectedDiscoveryError(
            "Invalid protected discovery request."
        )

    if db.get_bind().dialect.name != "postgresql":
        raise ProtectedDiscoveryError(
            "Platform transaction locking is unavailable."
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
        raise ProtectedDiscoveryError(
            "Data source unavailable."
        )

    require_data_source_connection_manager(
        db,
        user_id=user_id,
        project_id=source.project_id,
    )

    try:
        identity = db.scalar(
            select(PostgreSQLConnectionIdentity)
            .where(
                PostgreSQLConnectionIdentity.data_source_id
                == source.id
            )
            .with_for_update()
            .execution_options(
                populate_existing=True,
                autoflush=False,
            )
        )

        registration = build_postgresql_registered_scope(
            source, identity
        )

        require_postgresql_verification_configuration(settings)

        require_approved_postgresql_destination(
            host=registration.host,
            port=registration.port,
            allowed_destinations=(
                settings.postgresql_verification_allowed_destinations
            ),
        )

        binding = capture_postgresql_tls_binding(
            settings=settings
        )

        if binding.ca_sha256 != registration.trust_fingerprint:
            raise ProtectedDiscoveryError(
                "Registered TLS trust has changed."
            )

        approved_ip = resolve_approved_postgresql_ip(
            host=registration.host,
            port=registration.port,
            allowed_networks=(
                settings.postgresql_verification_allowed_ip_networks
            ),
        )

        config = DatabaseConnectionConfig(
            host=registration.host,
            port=registration.port,
            database=registration.database_name,
            username=username,
            ssl_mode="verify-full",
            host_address=approved_ip,
            connect_timeout_seconds=connect_timeout_seconds,
        )

        with protected_postgresql_connection_options(
            config=config,
            tls_binding=binding,
        ) as options:
            with psycopg.connect(
                **options,
                password=password.get_secret_value(),
            ) as connection:
                if not connection.pgconn.ssl_in_use:
                    raise ProtectedDiscoveryError(
                        "Protected TLS session required."
                    )

                with connection.cursor() as cursor:
                    cursor.execute(
                        "SET TRANSACTION ISOLATION LEVEL "
                        "REPEATABLE READ, READ ONLY"
                    )

                    cursor.execute(
                        "SELECT pg_catalog.set_config("
                        "'statement_timeout', %s, true)",
                        (str(statement_timeout_ms),),
                    )

                    cursor.execute(
                        "SELECT pg_catalog.set_config("
                        "'search_path', 'pg_catalog', true)"
                    )

                    observed = _read_session_identity(
                        cursor, config
                    )

                    visible_schemas = (
                        _discover_visible_schemas(cursor)
                        if capture_visible_schemas
                        else None
                    )

                    objects = _discover_metadata(cursor)

                    if _read_session_identity(
                        cursor, config
                    ) != observed:
                        raise ProtectedDiscoveryError(
                            "Source session identity changed."
                        )

                connection.rollback()

        if capture_postgresql_tls_binding(
            settings=settings
        ) != binding:
            raise ProtectedDiscoveryError(
                "TLS trust changed during discovery."
            )

        require_postgresql_verification_configuration(settings)

        require_approved_postgresql_destination(
            host=registration.host,
            port=registration.port,
            allowed_destinations=(
                settings.postgresql_verification_allowed_destinations
            ),
        )

        current_ip = resolve_approved_postgresql_ip(
            host=registration.host,
            port=registration.port,
            allowed_networks=(
                settings.postgresql_verification_allowed_ip_networks
            ),
        )

        if ip_address(current_ip) != ip_address(approved_ip):
            raise ProtectedDiscoveryError(
                "Approved destination changed."
            )

        return PostgreSQLDiscoveryObservation(
            registration=registration,
            principal=observed[0],
            server_identity=observed[1],
            database_identity=observed[2],
            server_ip=observed[3],
            objects=objects,
            visible_schemas=visible_schemas,
        )

    except ProtectedDiscoveryError:
        raise

    except Exception:
        raise ProtectedDiscoveryError(
            "Protected PostgreSQL discovery failed."
        ) from None
