"""Internal protected successful-outcome transaction staging.

NOT connected to API routes, runtime admission, or source measurement.

The caller must supply trustworthy connection evidence obtained from
an independently authorized execution workflow.

The caller owns the transaction and must commit or roll back. This
service does not establish source-workload termination or authorize
capacity release.
"""

from datetime import datetime
from ipaddress import ip_address
import re
from uuid import UUID

from sqlalchemy import select

from app.models.data_quality_execution_connection_authorization import (
    DataQualityExecutionConnectionAuthorization,
)
from app.services.postgresql_tls_binding import PostgreSQLTLSBinding

from app.models.data_quality_execution_capacity_reservation import (
    DataQualityExecutionCapacityReservation,
)
from app.models.data_quality_workload_ownership import (
    DataQualityWorkloadOwnership,
)
from app.services.data_quality_execution_persistence import (
    stage_successful_execution_outcome,
)
from app.services.data_quality_execution_protected_start import (
    _lock_authorized_protected_start,
)
from app.services.data_quality_execution_release_integrity import (
    validate_protected_workload,
)
from app.services.postgresql_execution_authorization import (
    PostgreSQLExecutionConnectionSnapshot,
    revalidate_postgresql_execution_connection,
)


def stage_protected_successful_execution(
    db,
    *,
    project_id: UUID,
    execution_id: UUID,
    actor_user_id: UUID,
    expected_source_id: UUID,
    connection_snapshot,
    measurement,
    completed_at: datetime,
):
    """Stage success only after locked protection and connection checks.

    Uses the caller's open transaction. Performs no source I/O,
    independent commit, workload cancellation, or capacity release.

    This is an internal staging primitive, not a complete execution
    authorization or proof that source measurement was protected.
    """
    if any(
        not isinstance(identity, UUID)
        for identity in (
            project_id,
            execution_id,
            actor_user_id,
            expected_source_id,
        )
    ):
        raise ValueError("Invalid protected execution identity.")

    if not isinstance(
        connection_snapshot, PostgreSQLExecutionConnectionSnapshot
    ):
        raise ValueError("Connection authorization snapshot is required.")

    config = getattr(connection_snapshot, "config", None)
    revision = getattr(
        connection_snapshot, "connection_revision", None
    )

    if config is None:
        raise ValueError("Connection configuration snapshot is required.")

    host = getattr(config, "host", None)
    port = getattr(config, "port", None)
    database = getattr(config, "database", None)
    approved_ip = getattr(config, "host_address", None)
    tls_binding = connection_snapshot.tls_binding

    if (
        not isinstance(tls_binding, PostgreSQLTLSBinding)
        or type(tls_binding.ca_sha256) is not str
        or re.fullmatch(r"[0-9a-f]{64}", tls_binding.ca_sha256) is None
        or type(approved_ip) is not str
        or not approved_ip
        or "%" in approved_ip
    ):
        raise ValueError("Invalid protected TLS authorization snapshot.")

    try:
        ip_address(approved_ip)
    except ValueError:
        raise ValueError("Invalid protected authorization IP.") from None

    if (
        not isinstance(host, str)
        or not host
        or type(port) is not int
        or not 1 <= port <= 65535
        or not isinstance(database, str)
        or not database
        or type(revision) is not int
        or revision <= 0
    ):
        raise ValueError("Invalid connection authorization snapshot.")

    # Authorize first; lock installation, source, then execution.
    # Ownership and reservations are revalidated under their own locks.
    execution, source_id, installation, source = (
        _lock_authorized_protected_start(
            db,
            project_id=project_id,
            execution_id=execution_id,
            actor_user_id=actor_user_id,
            expected_source_id=expected_source_id,
        )
    )

    if (
        execution.id != execution_id
        or execution.project_id != project_id
        or not isinstance(execution.rule_id, UUID)
    ):
        raise ValueError("Protected execution identity mismatch.")

    ownership = db.scalar(
        select(DataQualityWorkloadOwnership)
        .where(
            DataQualityWorkloadOwnership.execution_id == execution_id,
            DataQualityWorkloadOwnership.project_id == project_id,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )

    if ownership is None:
        raise ValueError("Protected execution ownership is missing.")

    if (
        ownership.execution_id != execution.id
        or ownership.project_id != execution.project_id
        or ownership.rule_id != execution.rule_id
        or ownership.data_source_id != expected_source_id
    ):
        raise ValueError(
            "Protected workload identity or source mismatch."
        )

    if ownership.ownership_state != "reserved":
        raise ValueError(
            "Successful execution requires reserved ownership."
        )

    reservations = list(
        db.scalars(
            select(DataQualityExecutionCapacityReservation)
            .where(
                DataQualityExecutionCapacityReservation.ownership_id
                == ownership.id
            )
            .order_by(DataQualityExecutionCapacityReservation.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        ).all()
    )

    validate_protected_workload(
        ownership=ownership,
        reservations=reservations,
    )

    if (
        len(reservations) != 2
        or any(
            reservation.reservation_state != "reserved"
            for reservation in reservations
        )
    ):
        raise ValueError(
            "Successful execution requires two reserved capacity records."
        )

    by_scope = {
        reservation.reservation_scope: reservation
        for reservation in reservations
    }

    if (
        by_scope["installation"].capacity_control_id != installation.id
        or by_scope["source"].capacity_control_id != source.id
    ):
        raise ValueError(
            "Protected success capacity control identity mismatch."
        )
    # Lock execution-specific evidence before the registered identity.
    evidence = db.scalar(
        select(DataQualityExecutionConnectionAuthorization)
        .where(
            DataQualityExecutionConnectionAuthorization.execution_id
            == execution_id,
            DataQualityExecutionConnectionAuthorization.project_id
            == project_id,
            DataQualityExecutionConnectionAuthorization.data_source_id
            == expected_source_id,
        )
        .execution_options(populate_existing=True, autoflush=False)
        .with_for_update()
    )

    if (
        evidence is None
        or evidence.execution_id != execution_id
        or evidence.project_id != project_id
        or evidence.data_source_id != expected_source_id
        or type(evidence.connection_revision) is not int
        or evidence.connection_revision != revision
        or evidence.authorized_host != host
        or type(evidence.authorized_port) is not int
        or evidence.authorized_port != port
        or evidence.authorized_database != database
        or evidence.authorized_ip != approved_ip
        or getattr(evidence, "authorized_ca_sha256", None)
        != tls_binding.ca_sha256
        or not isinstance(evidence.authorized_at, datetime)
        or evidence.authorized_at.tzinfo is None
        or evidence.authorized_at.utcoffset() is None
    ):
        raise ValueError(
            "Persisted protected execution authorization does not match."
        )

    # The registered connection is revalidated under its own row lock
    # before any successful-outcome mutation.
    revalidate_postgresql_execution_connection(
        db,
        data_source_id=expected_source_id,
        expected_host=host,
        expected_port=port,
        expected_database=database,
        expected_revision=revision,
        expected_tls_binding=connection_snapshot.tls_binding,
    )

    return stage_successful_execution_outcome(
        db,
        execution=execution,
        measurement=measurement,
        completed_at=completed_at,
    )
