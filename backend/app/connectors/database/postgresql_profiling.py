"""Read-only aggregate profiling for PostgreSQL fields."""

from contextlib import nullcontext
from collections.abc import Callable
from ipaddress import ip_address

import psycopg
from psycopg import sql
from pydantic import SecretStr

from app.connectors.database.base import DatabaseConnectionConfig
from app.connectors.database.postgresql_connector import (
    _OmittedTLSBinding,
    _TLS_BINDING_OMITTED,
)
from app.connectors.database.postgresql_protected_connection import (
    protected_postgresql_connection_options,
)
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBinding,
    PostgreSQLTLSBindingError,
)
from app.core.config import settings
from app.profiling.database_profile import DatabaseFieldProfile
from app.services.postgresql_profiling_execution_policy import (
    require_postgresql_profiling_execution_enabled,
)


class _OmittedProtectedPassword:
    """Internal marker for an omitted protected password argument."""

    __slots__ = ()


_PROTECTED_PASSWORD_OMITTED = _OmittedProtectedPassword()


def profile_postgresql_field(
    *,
    config: DatabaseConnectionConfig,
    schema_name: str,
    object_name: str,
    field_name: str,
    include_distinct: bool = False,
    password: str | None = None,
    statement_timeout_ms: int = 30000,
    ssl_root_cert: str | None = None,
    tls_binding: PostgreSQLTLSBinding | None | _OmittedTLSBinding = (
        _TLS_BINDING_OMITTED
    ),
    protected_password: SecretStr | None | _OmittedProtectedPassword = (
        _PROTECTED_PASSWORD_OMITTED
    ),
    before_measurement: Callable | None = None,
) -> DatabaseFieldProfile:
    """Calculate observed field statistics using source-side aggregates.

    Protected credentials require a trusted, previously authorized
    caller. This function enforces local execution prerequisites but
    does not establish source authorization or account approval.

    Only an omitted protected_password selects the legacy path.
    Explicitly supplied invalid credentials, including None, are
    rejected without falling back to legacy authentication.
    """

    protected = protected_password is not _PROTECTED_PASSWORD_OMITTED

    if before_measurement is not None:
        if not protected or not callable(before_measurement):
            raise ValueError(
                "Session capture requires protected profiling."
            )

    if not protected and tls_binding is not _TLS_BINDING_OMITTED:
        raise PostgreSQLTLSBindingError(
            "Protected PostgreSQL profiling credentials are required."
        )

    if protected:
        require_postgresql_profiling_execution_enabled(settings)

        if password is not None:
            raise ValueError(
                "Conflicting PostgreSQL profiling credentials."
            )

        if (
            type(protected_password) is not SecretStr
            or len(protected_password) == 0
        ):
            raise ValueError(
                "A nonempty protected PostgreSQL password is required."
            )

        if not isinstance(config, DatabaseConnectionConfig):
            raise ValueError(
                "Invalid PostgreSQL profiling connection configuration."
            )

        if config.ssl_mode != "verify-full":
            raise ValueError(
                "Protected PostgreSQL profiling requires verify-full TLS."
            )

        if (
            type(config.host_address) is not str
            or not config.host_address
            or "%" in config.host_address
        ):
            raise ValueError(
                "Protected PostgreSQL profiling requires a pinned IP."
            )

        try:
            ip_address(config.host_address)
        except ValueError:
            raise ValueError(
                "Protected PostgreSQL profiling requires a pinned IP."
            ) from None

        if type(tls_binding) is not PostgreSQLTLSBinding:
            raise PostgreSQLTLSBindingError(
                "Trusted PostgreSQL TLS binding is required."
            )

        if (
            type(config.username) is not str
            or not config.username.strip()
            or "\x00" in config.username
        ):
            raise ValueError(
                "Protected PostgreSQL profiling requires a database username."
            )

        if (
            type(config.connect_timeout_seconds) is not int
            or config.connect_timeout_seconds <= 0
        ):
            raise ValueError(
                "Invalid PostgreSQL profiling connection timeout."
            )

        if type(statement_timeout_ms) is not int:
            raise ValueError("Invalid statement timeout.")

    if not all((schema_name, object_name, field_name)):
        raise ValueError("Schema, object, and field names are required.")

    if not 1 <= statement_timeout_ms <= 300000:
        raise ValueError("Invalid statement timeout.")

    field = sql.Identifier(field_name)
    table = sql.Identifier(schema_name, object_name)

    distinct_expression = (
        sql.SQL("COUNT(DISTINCT {field})").format(field=field)
        if include_distinct
        else sql.SQL("NULL::bigint")
    )

    query = sql.SQL(
        """
        SELECT
            COUNT(*) AS row_count,
            COUNT(*) FILTER (
                WHERE {field} IS NULL
            ) AS null_count,
            {distinct_expression} AS distinct_count
        FROM {table}
        """
    ).format(
        field=field,
        table=table,
        distinct_expression=distinct_expression,
    )

    try:
        from app.connectors.database.postgresql_connector import (
            PostgreSQLConnector,
        )

        options_context = (
            protected_postgresql_connection_options(
                config=config,
                tls_binding=tls_binding,
                ssl_root_cert=ssl_root_cert,
            )
            if protected
            else nullcontext(PostgreSQLConnector()._connection_options(
                config,
                password,
                ssl_root_cert=ssl_root_cert,
            ))
        )

        with options_context as connection_options:
            if protected:
                connection_context = psycopg.connect(
                    **connection_options,
                    password=protected_password.get_secret_value(),
                )
            else:
                connection_context = psycopg.connect(**connection_options)

            with connection_context as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")

                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (str(statement_timeout_ms),),
                    )

                    if before_measurement is not None:
                        before_measurement(connection)

                    cursor.execute(query)
                    result = cursor.fetchone()

        if result is None:
            raise RuntimeError("Profiling returned no result.")

        return DatabaseFieldProfile(
            schema_name=schema_name,
            object_name=object_name,
            field_name=field_name,
            row_count=int(result[0]),
            null_count=int(result[1]),
            distinct_count=(
                int(result[2])
                if result[2] is not None
                else None
            ),
        )

    except psycopg.Error:
        raise ConnectionError(
            "PostgreSQL field profiling failed."
        ) from None
