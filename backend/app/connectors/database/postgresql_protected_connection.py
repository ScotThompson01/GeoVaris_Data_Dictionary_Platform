"""Shared trusted TLS boundary for protected PostgreSQL connections.

This module prepares non-secret connection options and manages a
private trusted CA copy. It does not connect to databases, resolve
destinations, authorize workloads, or persist credentials.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from ipaddress import ip_address
from typing import Any

from app.connectors.database.base import DatabaseConnectionConfig
from app.core.config import settings
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBinding,
    PostgreSQLTLSBindingError,
    materialize_postgresql_tls_binding,
)


def _require_nonempty_string(value: object) -> None:
    """Reject malformed protected connection configuration."""

    if (
        type(value) is not str
        or not value.strip()
        or "\x00" in value
    ):
        raise PostgreSQLTLSBindingError(
            "Invalid protected PostgreSQL connection configuration."
        )


def _validate_protected_configuration(
    config: DatabaseConnectionConfig,
) -> None:
    """Require a pinned, hostname-verifying TLS configuration."""

    if not isinstance(config, DatabaseConnectionConfig):
        raise PostgreSQLTLSBindingError(
            "Invalid protected PostgreSQL connection configuration."
        )

    _require_nonempty_string(config.host)
    _require_nonempty_string(config.database)
    _require_nonempty_string(config.username)

    if "," in config.host or config.host.startswith("/"):
        raise PostgreSQLTLSBindingError(
            "Invalid protected PostgreSQL hostname."
        )

    if (
        type(config.port) is not int
        or not 1 <= config.port <= 65535
    ):
        raise PostgreSQLTLSBindingError(
            "Invalid protected PostgreSQL port."
        )

    if config.ssl_mode != "verify-full":
        raise PostgreSQLTLSBindingError(
            "Protected PostgreSQL connections require verify-full TLS."
        )

    if (
        type(config.connect_timeout_seconds) is not int
        or config.connect_timeout_seconds <= 0
    ):
        raise PostgreSQLTLSBindingError(
            "Invalid protected PostgreSQL connection timeout."
        )

    address = config.host_address

    if (
        type(address) is not str
        or not address
        or "%" in address
    ):
        raise PostgreSQLTLSBindingError(
            "Protected PostgreSQL connections require a pinned IP."
        )

    try:
        ip_address(address)
    except ValueError:
        raise PostgreSQLTLSBindingError(
            "Protected PostgreSQL connections require a pinned IP."
        ) from None


@contextmanager
def protected_postgresql_connection_options(
    *,
    config: DatabaseConnectionConfig,
    tls_binding: PostgreSQLTLSBinding,
    ssl_root_cert: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield trusted, non-secret PostgreSQL connection options.

    The caller must keep this context open until the driver connection
    and its cursors have closed.

    Destination and workload authorization remain the responsibility
    of the calling service. A TLS binding is not an authorization token.
    """

    if type(tls_binding) is not PostgreSQLTLSBinding:
        raise PostgreSQLTLSBindingError(
            "Trusted PostgreSQL TLS binding is required."
        )

    if ssl_root_cert is not None:
        raise PostgreSQLTLSBindingError(
            "Caller-supplied CA paths are not permitted for protected "
            "PostgreSQL connections."
        )

    _validate_protected_configuration(config)

    with materialize_postgresql_tls_binding(
        settings=settings,
        binding=tls_binding,
    ) as private_ca_path:
        yield {
            "host": config.host,
            "hostaddr": config.host_address,
            "port": config.port,
            "dbname": config.database,
            "user": config.username,
            "connect_timeout": config.connect_timeout_seconds,
            "sslmode": "verify-full",
            "sslrootcert": private_ca_path,
            "gssencmode": "disable",
            "options": "-c default_transaction_read_only=on",
        }
