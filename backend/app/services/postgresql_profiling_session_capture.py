"""Capture non-secret session evidence before source measurement."""

from datetime import datetime
from ipaddress import ip_address
import re
from uuid import UUID

from sqlalchemy import text

from app.models.postgresql_profiling_session_evidence import (
    PostgreSQLProfilingSessionEvidence,
)


class PostgreSQLProfilingSessionCaptureError(RuntimeError):
    """Safe failure to establish durable source session evidence."""


SESSION_IDENTITY_QUERY = """
SELECT
    pg_catalog.pg_backend_pid(),
    activity.backend_start,
    pg_catalog.pg_postmaster_start_time(),
    control.system_identifier::text,
    pg_catalog.current_database(),
    current_user,
    pg_catalog.host(pg_catalog.inet_server_addr()),
    pg_catalog.inet_server_port()
FROM pg_catalog.pg_stat_activity AS activity
CROSS JOIN pg_catalog.pg_control_system() AS control
WHERE activity.pid = pg_catalog.pg_backend_pid()
"""


def _aware(value):
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _require_identity(connection, snapshot):
    if connection.pgconn.ssl_in_use is not True:
        raise PostgreSQLProfilingSessionCaptureError(
            "Protected session TLS is unavailable."
        )

    with connection.cursor() as cursor:
        cursor.execute(SESSION_IDENTITY_QUERY)
        row = cursor.fetchone()

    if row is None or len(row) != 8:
        raise PostgreSQLProfilingSessionCaptureError(
            "Source session identity is unavailable."
        )

    (
        pid,
        backend_start,
        server_start,
        system_id,
        database,
        username,
        server_ip,
        server_port,
    ) = row

    config = snapshot.config
    fingerprint = snapshot.tls_binding.ca_sha256

    if (
        type(pid) is not int
        or pid <= 0
        or not _aware(backend_start)
        or not _aware(server_start)
        or backend_start < server_start
        or type(system_id) is not str
        or re.fullmatch(r"[0-9]{1,20}", system_id) is None
        or database != config.database
        or username != config.username
        or server_port != config.port
        or ip_address(server_ip) != ip_address(config.host_address)
        or type(snapshot.connection_revision) is not int
        or snapshot.connection_revision <= 0
        or type(fingerprint) is not str
        or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
    ):
        raise PostgreSQLProfilingSessionCaptureError(
            "Source session identity does not match authorization."
        )

    return dict(
        connection_revision=snapshot.connection_revision,
        source_host=config.host,
        source_port=config.port,
        source_database=config.database,
        source_ip=str(ip_address(server_ip)),
        source_username=config.username,
        ca_sha256=fingerprint,
        server_system_identifier=system_id,
        backend_pid=pid,
        backend_started_at=backend_start,
        server_started_at=server_start,
    )


def capture_and_commit_session_evidence(
    *,
    connection,
    workload_id: UUID,
    snapshot,
    session_factory,
) -> None:
    """Commit evidence before allowing the aggregate query.

    The caller must retain capacity and authorization locks.
    The independent metadata transaction must not update ownership.
    A failed or uncertain commit prevents measurement.
    """

    try:
        if not isinstance(workload_id, UUID):
            raise ValueError("Invalid workload identity.")

        identity = _require_identity(connection, snapshot)

        db = session_factory()

        try:
            metadata_connection = db.connection()

            if (
                metadata_connection.dialect.name != "postgresql"
                or metadata_connection.get_isolation_level()
                != "READ COMMITTED"
            ):
                raise ValueError("Invalid metadata transaction.")

            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '10s'"))

            db.add(
                PostgreSQLProfilingSessionEvidence(
                    workload_id=workload_id,
                    **identity,
                )
            )

            db.flush()
            db.commit()

        except BaseException:
            try:
                db.rollback()
            except Exception:
                pass
            raise

        finally:
            db.close()

    except Exception:
        raise PostgreSQLProfilingSessionCaptureError(
            "Durable source session evidence could not be established."
        ) from None
