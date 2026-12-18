"""Protected, observation-only SQL Server metadata discovery.

The deployment policy must originate from trusted configuration,
not an HTTP request.

This service does not persist metadata or establish historical
snapshot eligibility. The caller owns the platform transaction.
"""

import ipaddress
import re

from dataclasses import dataclass, field
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.sqlserver_connection_identity import (
    SQLServerConnectionIdentity,
)
from app.services.project_authorization import (
    require_data_source_connection_manager,
)
from app.services.sqlserver_protected_connection import (
    SQLServerDeploymentPolicy,
    open_protected_sqlserver_connection,
)


MAX_OBJECTS = 10000
MAX_FIELDS = 250000


class ProtectedSQLServerDiscoveryError(ValueError):
    """Sanitized protected discovery failure."""


@dataclass(frozen=True)
class SQLServerSessionIdentity:
    database_name: str = field(repr=False)
    principal: str = field(repr=False)
    original_login: str = field(repr=False)
    server_identity: str = field(repr=False)
    database_identity: str = field(repr=False)
    server_ip: str = field(repr=False)
    server_port: int
    session_id: int


@dataclass(frozen=True)
class SQLServerObservedField:
    field_name: str = field(repr=False)
    ordinal_position: int
    native_data_type: str
    max_length: int | None
    precision: int | None
    scale: int | None
    is_nullable: bool
    is_primary_key: bool
    is_unique: bool


@dataclass(frozen=True)
class SQLServerObservedObject:
    schema_name: str = field(repr=False)
    object_name: str = field(repr=False)
    object_type: str
    native_object_id: int
    fields: tuple[SQLServerObservedField, ...] = field(
        repr=False
    )


@dataclass(frozen=True)
class SQLServerDiscoveryObservation:
    data_source_id: UUID
    connection_revision: int
    trust_fingerprint: str = field(repr=False)
    approved_ip: str = field(repr=False)
    identity: SQLServerSessionIdentity = field(repr=False)
    objects: tuple[SQLServerObservedObject, ...] = field(
        repr=False
    )
    visible_schemas: tuple[str, ...] | None = field(
        default=None,
        repr=False,
    )
    history_eligible: bool = field(
        default=False,
        init=False,
    )


def _require(condition: bool) -> None:
    if not condition:
        raise ProtectedSQLServerDiscoveryError(
            "Protected SQL Server discovery requirements not met."
        )


def _valid_text(value, maximum=255):
    return (
        type(value) is str
        and 1 <= len(value) <= maximum
        and value == value.strip()
        and all(
            ord(character) >= 32
            and ord(character) != 127
            for character in value
        )
    )


def _read_session_identity(
    cursor,
    *,
    database_name,
    username,
    address,
    port,
):
    cursor.execute(
        """
        SELECT
            DB_NAME(),
            SUSER_SNAME(),
            ORIGINAL_LOGIN(),
            CONVERT(nvarchar(255), SERVERPROPERTY('ServerName')),
            CONVERT(nvarchar(20), DB_ID()),
            CONVERT(varchar(64),
                CONNECTIONPROPERTY('local_net_address')),
            CONVERT(int,
                CONNECTIONPROPERTY('local_tcp_port')),
            @@SPID,
            CONVERT(varchar(40),
                CONNECTIONPROPERTY('net_transport'))
        """
    )

    row = cursor.fetchone()

    _require(row is not None and len(row) == 9)

    (
        database,
        principal,
        original_login,
        server,
        database_id,
        server_ip,
        server_port,
        session_id,
        transport,
    ) = row

    _require(database == database_name)
    _require(principal == username)
    _require(original_login == username)

    _require(_valid_text(server))

    _require(
        type(database_id) is str
        and re.fullmatch(r"[0-9]{1,10}", database_id)
        is not None
        and int(database_id) > 0
    )

    _require(
        ipaddress.ip_address(server_ip)
        == ipaddress.ip_address(address)
    )

    _require(server_port == port)
    _require(type(session_id) is int and session_id > 0)
    _require(transport == "TCP")

    return SQLServerSessionIdentity(
        database_name=database,
        principal=principal,
        original_login=original_login,
        server_identity=server,
        database_identity=database_id,
        server_ip=str(ipaddress.ip_address(server_ip)),
        server_port=server_port,
        session_id=session_id,
    )


def _discover_fields(cursor, object_id):
    cursor.execute(
        """
        SELECT
            c.name,
            c.column_id,
            t.name,
            c.max_length,
            c.precision,
            c.scale,
            c.is_nullable,
            CASE WHEN EXISTS (
                SELECT 1
                FROM sys.indexes AS i
                JOIN sys.index_columns AS ic
                  ON ic.object_id = i.object_id
                 AND ic.index_id = i.index_id
                WHERE i.object_id = c.object_id
                  AND i.is_primary_key = 1
                  AND i.is_disabled = 0
                  AND ic.column_id = c.column_id
                  AND ic.key_ordinal > 0
            ) THEN 1 ELSE 0 END,
            CASE WHEN EXISTS (
                SELECT 1
                FROM sys.indexes AS i
                JOIN sys.index_columns AS ic
                  ON ic.object_id = i.object_id
                 AND ic.index_id = i.index_id
                WHERE i.object_id = c.object_id
                  AND i.is_unique = 1
                  AND i.is_disabled = 0
                  AND i.is_hypothetical = 0
                  AND i.has_filter = 0
                  AND ic.column_id = c.column_id
                  AND ic.key_ordinal > 0
                  AND (
                      SELECT COUNT(*)
                      FROM sys.index_columns AS keys_only
                      WHERE keys_only.object_id = i.object_id
                        AND keys_only.index_id = i.index_id
                        AND keys_only.key_ordinal > 0
                  ) = 1
            ) THEN 1 ELSE 0 END
        FROM sys.columns AS c
        JOIN sys.types AS t
          ON t.user_type_id = c.user_type_id
        WHERE c.object_id = ?
        ORDER BY c.column_id
        """,
        object_id,
    )

    rows = cursor.fetchmany(MAX_FIELDS + 1)

    _require(0 < len(rows) <= MAX_FIELDS)

    fields = []
    names = set()
    ordinals = set()

    for row in rows:
        _require(len(row) == 9)

        (
            name,
            ordinal,
            native_type,
            length,
            precision,
            scale,
            nullable,
            primary_key,
            unique,
        ) = row

        _require(_valid_text(name, 128))
        _require(_valid_text(native_type, 128))

        _require(
            type(ordinal) is int
            and ordinal > 0
            and ordinal not in ordinals
            and name not in names
        )

        _require(type(length) is int and length >= -1)
        _require(type(precision) is int and precision >= 0)
        _require(type(scale) is int and scale >= 0)

        _require(nullable in (0, 1))
        _require(primary_key in (0, 1))
        _require(unique in (0, 1))

        names.add(name)
        ordinals.add(ordinal)

        # SQL Server reports max_length in bytes.
        # Unicode character capacities require division by two.
        # -1 represents MAX rather than a finite capacity.
        if length == -1:
            max_length = None

        elif native_type.lower() in ("nchar", "nvarchar"):
            _require(length % 2 == 0)
            max_length = length // 2

        elif native_type.lower() in (
            "char",
            "varchar",
            "binary",
            "varbinary",
        ):
            max_length = length

        else:
            max_length = None

        numeric = native_type.lower() in (
            "decimal",
            "numeric",
            "money",
            "smallmoney",
            "float",
            "real",
            "tinyint",
            "smallint",
            "int",
            "bigint",
        )

        fields.append(
            SQLServerObservedField(
                field_name=name,
                ordinal_position=ordinal,
                native_data_type=native_type,
                max_length=max_length,
                precision=precision if numeric else None,
                scale=scale if numeric else None,
                is_nullable=bool(nullable),
                is_primary_key=bool(primary_key),
                is_unique=bool(unique),
            )
        )

    return tuple(fields)


def _discover_metadata(cursor):
    cursor.execute(
        """
        SELECT TOP (10001)
            s.name,
            o.name,
            RTRIM(o.type),
            o.object_id
        FROM sys.objects AS o
        JOIN sys.schemas AS s
          ON s.schema_id = o.schema_id
        WHERE o.type IN ('U', 'V')
          AND o.is_ms_shipped = 0
        ORDER BY s.name, o.name, o.object_id
        """
    )

    rows = cursor.fetchmany(MAX_OBJECTS + 1)

    _require(len(rows) <= MAX_OBJECTS)

    objects = []
    identities = set()
    names = set()
    field_count = 0

    for row in rows:
        _require(len(row) == 4)

        schema, name, object_type, object_id = row

        _require(_valid_text(schema, 128))
        _require(_valid_text(name, 128))
        _require(object_type in ("U", "V"))

        _require(
            type(object_id) is int
            and object_id != 0
            and object_id not in identities
            and (schema, name) not in names
        )

        identities.add(object_id)
        names.add((schema, name))

        fields = _discover_fields(
            cursor,
            object_id,
        )

        field_count += len(fields)

        _require(field_count <= MAX_FIELDS)

        objects.append(
            SQLServerObservedObject(
                schema_name=schema,
                object_name=name,
                object_type=(
                    "table"
                    if object_type == "U"
                    else "view"
                ),
                native_object_id=object_id,
                fields=fields,
            )
        )

    return tuple(objects)


def _read_stable_metadata(cursor):
    """Reject metadata drift between two ordered discovery passes.

    Both passes use the same protected source cursor.
    Matching observations provide a stability check, not a
    transactional snapshot guarantee.
    """
    first = _discover_metadata(cursor)
    _require(first == _discover_metadata(cursor))
    return first


def _read_visible_schemas(cursor) -> tuple[str, ...]:
    """Capture the complete visible SQL Server schema inventory."""

    cursor.execute(
        """
        SELECT TOP (10001)
            s.name
        FROM sys.schemas AS s
        ORDER BY s.name, s.schema_id
        """
    )

    rows = cursor.fetchmany(MAX_OBJECTS + 1)

    _require(0 < len(rows) <= MAX_OBJECTS)

    names = []
    seen = set()

    for row in rows:
        _require(len(row) == 1)

        name = row[0]

        _require(_valid_text(name, 128))
        _require(name not in seen)

        seen.add(name)
        names.append(name)

    return tuple(names)


def _read_metadata_with_schema_visibility(cursor):
    """Reject schema visibility drift across metadata discovery."""

    before = _read_visible_schemas(cursor)

    objects = _read_stable_metadata(cursor)

    after = _read_visible_schemas(cursor)

    _require(before == after)

    visible = frozenset(before)

    _require(
        all(
            item.schema_name in visible
            for item in objects
        )
    )

    return objects, before


def observe_protected_sqlserver(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    username: str,
    password: SecretStr,
    policy: SQLServerDeploymentPolicy,
    connect_timeout_seconds: int = 10,
    query_timeout_seconds: int = 30,
    capture_visible_schemas: bool = False,
) -> SQLServerDiscoveryObservation:
    """Observe visible SQL Server metadata in one protected session.

    The policy must be supplied by trusted application code.
    The caller must use a clean platform transaction and roll
    back on failure. No platform or source data is committed.
    """

    _require(type(user_id) is UUID)
    _require(type(data_source_id) is UUID)
    _require(_valid_text(username, 128))

    _require(
        type(password) is SecretStr
        and bool(password.get_secret_value())
    )

    _require(type(capture_visible_schemas) is bool)
    _require(type(policy) is SQLServerDeploymentPolicy)
    _require(policy.enabled is True)

    _require(
        db.get_bind().dialect.name == "postgresql"
    )

    source = db.execute(
        select(DataSource)
        .where(DataSource.id == data_source_id)
        .with_for_update()
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
    ).scalar_one_or_none()

    _require(source is not None)

    require_data_source_connection_manager(
        db,
        user_id=user_id,
        project_id=source.project_id,
    )

    _require(source.is_active is True)
    _require(source.source_type == "sql_server")
    _require(source.connection_mode == "database")

    registration = db.execute(
        select(SQLServerConnectionIdentity)
        .where(
            SQLServerConnectionIdentity.data_source_id
            == data_source_id
        )
        .with_for_update()
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
    ).scalar_one_or_none()

    _require(registration is not None)
    _require(registration.data_source_id == data_source_id)
    _require(registration.is_verified is True)

    _require(
        registration.verified_at is not None
        and registration.verified_at.utcoffset() is not None
    )

    revision = registration.connection_revision
    fingerprint = registration.verified_trust_sha256

    _require(type(revision) is int and revision >= 1)

    _require(
        type(fingerprint) is str
        and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        is not None
    )

    try:
        with open_protected_sqlserver_connection(
            policy=policy,
            host=registration.host,
            port=registration.port,
            database=registration.database_name,
            username=username,
            password=password,
            verified_trust_sha256=fingerprint,
            connect_timeout_seconds=connect_timeout_seconds,
            query_timeout_seconds=query_timeout_seconds,
        ) as (connection, address):

            cursor = connection.cursor()

            try:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
                )

                cursor.execute(
                    "SET LOCK_TIMEOUT 10000"
                )

                identity_arguments = {
                    "database_name": registration.database_name,
                    "username": username,
                    "address": address,
                    "port": registration.port,
                }

                before = _read_session_identity(
                    cursor,
                    **identity_arguments,
                )

                visible_schemas = None

                if capture_visible_schemas:
                    objects, visible_schemas = (
                        _read_metadata_with_schema_visibility(cursor)
                    )
                else:
                    objects = _read_stable_metadata(cursor)

                after = _read_session_identity(
                    cursor,
                    **identity_arguments,
                )

                _require(before == after)

                # Preserve the independently approved destination.
                # Never derive the approved value from session metadata.
                _require(type(address) is str)
                approved_ip = str(ipaddress.ip_address(address))

                _require(
                    ipaddress.ip_address(before.server_ip)
                    == ipaddress.ip_address(approved_ip)
                )

            finally:
                cursor.close()

        return SQLServerDiscoveryObservation(
            data_source_id=data_source_id,
            connection_revision=revision,
            trust_fingerprint=fingerprint,
            approved_ip=approved_ip,
            visible_schemas=visible_schemas,
            identity=before,
            objects=objects,
        )

    except ProtectedSQLServerDiscoveryError:
        raise

    except Exception:
        raise ProtectedSQLServerDiscoveryError(
            "Protected SQL Server discovery failed."
        ) from None
