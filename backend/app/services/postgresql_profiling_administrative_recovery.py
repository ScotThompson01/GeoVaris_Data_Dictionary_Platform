"""Internal fail-closed PostgreSQL profiling recovery.

No API route, automatic release, source termination command,
or runtime activation is provided.
"""

from datetime import datetime, timezone
from ipaddress import ip_address
import json
from uuid import UUID

import psycopg
from pydantic import SecretStr
from sqlalchemy import select, text

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.user import User
from app.models.data_source import DataSource
from app.models.data_quality_workload_resolution_grant import (
    DataQualityWorkloadResolutionGrant,
)
from app.models.postgresql_profiling_workload import (
    PostgreSQLProfilingWorkload,
)
from app.models.postgresql_profiling_session_evidence import (
    PostgreSQLProfilingSessionEvidence,
)
from app.services.data_quality_execution_capacity_locks import (
    lock_existing_execution_capacity_controls,
)
from app.services.postgresql_profiling_execution_policy import (
    require_postgresql_profiling_execution_enabled,
)
from app.services.postgresql_profiling_connection_authorization import (
    authorize_postgresql_profiling_connection,
    revalidate_postgresql_profiling_connection,
)
from app.services.postgresql_profiling_account_approval import (
    require_postgresql_profiling_account_approval,
)
from app.services.postgresql_profiling_credential_handoff import (
    prepare_postgresql_profiling_credentials,
)
from app.services.postgresql_profiling_orchestration import (
    _locked,
    _require_transaction,
    _require_session_authority,
    _run_measurement_transaction,
)
from app.services.postgresql_profiling_session_capture import (
    _require_identity,
)
from app.connectors.database.postgresql_protected_connection import (
    protected_postgresql_connection_options,
)


class PostgreSQLProfilingRecoveryError(RuntimeError):
    """Safe administrative recovery failure."""


TERMINATION_QUERY = """
SELECT NOT EXISTS (
    SELECT 1
    FROM pg_catalog.pg_stat_activity
    WHERE pid = %s
)
"""


def _deny():
    raise PostgreSQLProfilingRecoveryError(
        "Profiling recovery requires verified termination "
        "and current administrative authority."
    )


def _require_admin(
    *,
    db,
    user_id,
    data_source_id,
    session_token,
):
    project_id = _require_session_authority(
        db=db,
        user_id=user_id,
        data_source_id=data_source_id,
        session_token=session_token,
    )

    actor = _locked(db, User, user_id)

    if (
        actor is None
        or actor.is_active is not True
        or actor.is_installation_admin is not True
    ):
        _deny()

    grant = db.scalar(
        select(DataQualityWorkloadResolutionGrant)
        .where(
            DataQualityWorkloadResolutionGrant.user_id == user_id,
            DataQualityWorkloadResolutionGrant.project_id == project_id,
        )
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
        .with_for_update()
    )

    if (
        grant is None
        or grant.user_id != user_id
        or grant.project_id != project_id
        or grant.revoked_at is not None
        or not isinstance(grant.id, UUID)
    ):
        _deny()

    return project_id, grant.id


def _require_active_workload(
    workload,
    *,
    workload_id,
    project_id,
    data_source_id,
):
    if (
        workload is None
        or workload.id != workload_id
        or workload.project_id != project_id
        or workload.data_source_id != data_source_id
        or workload.ownership_state not in (
            "reserved", "unresolved"
        )
        or workload.released_at is not None
        or workload.release_reason is not None
        or workload.release_evidence_reference is not None
    ):
        _deny()


def _require_evidence_matches(
    evidence,
    workload,
    snapshot,
):
    if evidence is None:
        _deny()

    config = snapshot.config

    if (
        evidence.workload_id != workload.id
        or evidence.recorded_at < workload.created_at
        or evidence.connection_revision
        != snapshot.connection_revision
        or evidence.source_host != config.host
        or evidence.source_port != config.port
        or evidence.source_database != config.database
        or evidence.source_username != config.username
        or ip_address(evidence.source_ip)
        != ip_address(config.host_address)
        or evidence.ca_sha256
        != snapshot.tls_binding.ca_sha256
    ):
        _deny()


def _require_same_server(evidence, observed):
    if (
        observed["server_system_identifier"]
        != evidence.server_system_identifier
        or observed["server_started_at"]
        != evidence.server_started_at
        or observed["backend_pid"] == evidence.backend_pid
    ):
        _deny()


def _verify_termination(
    *,
    evidence,
    snapshot,
    password,
):
    """Independently inspect the original protected destination.

    Require the same server instance and source account.
    Any PID reuse is conservatively treated as unresolved.
    No source session is cancelled or terminated.
    """

    with protected_postgresql_connection_options(
        config=snapshot.config,
        tls_binding=snapshot.tls_binding,
    ) as options:
        with psycopg.connect(
            **options,
            password=password.get_secret_value(),
        ) as connection:

            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(
                    "SELECT pg_catalog.set_config("
                    "'statement_timeout', '10000', true)"
                )

            observed = _require_identity(
                connection, snapshot
            )

            _require_same_server(evidence, observed)

            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_catalog.pg_stat_clear_snapshot()"
                )

                cursor.execute(
                    TERMINATION_QUERY,
                    (evidence.backend_pid,),
                )

                result = cursor.fetchone()

                if result != (True,):
                    _deny()

    return datetime.now(timezone.utc)


def _release_verified_workload(
    *,
    db,
    workload,
    actor_id,
    grant_id,
    evidence,
    verified_at,
):
    """Stage release and structured audit in one transaction."""

    if (
        not isinstance(verified_at, datetime)
        or verified_at.tzinfo is None
        or verified_at.utcoffset() is None
        or verified_at < evidence.recorded_at
        or verified_at > datetime.now(timezone.utc)
        or workload.ownership_state not in (
            "reserved", "unresolved"
        )
        or not isinstance(actor_id, UUID)
        or not isinstance(grant_id, UUID)
    ):
        _deny()

    audit = json.dumps(
        {
            "version": 1,
            "type": "verified_source_termination",
            "workload_id": str(workload.id),
            "actor_id": str(actor_id),
            "resolution_grant_id": str(grant_id),
            "verified_at": verified_at.isoformat(),
            "connection_revision": evidence.connection_revision,
            "backend_pid": evidence.backend_pid,
            "backend_started_at":
                evidence.backend_started_at.isoformat(),
            "server_system_identifier":
                evidence.server_system_identifier,
            "server_started_at":
                evidence.server_started_at.isoformat(),
            "ca_sha256": evidence.ca_sha256,
        },
        separators=(",", ":"),
        sort_keys=True,
    )

    if len(audit) > 1000:
        _deny()

    workload.ownership_state = "released"
    workload.released_at = datetime.now(timezone.utc)
    workload.release_reason = (
        "administrative_verified_source_termination"
    )
    workload.release_evidence_reference = audit

    db.flush()

    return workload.id


def _stage_recovery(
    *,
    db,
    workload_id,
    data_source_id,
    user_id,
    session_token,
    password,
):
    require_postgresql_profiling_execution_enabled(settings)
    _require_transaction(db)

    db.execute(text("SET LOCAL lock_timeout = '10s'"))
    db.execute(text("SET LOCAL statement_timeout = '20s'"))

    lock_existing_execution_capacity_controls(
        db,
        data_source_id=data_source_id,
    )

    project_id, grant_id = _require_admin(
        db=db,
        user_id=user_id,
        data_source_id=data_source_id,
        session_token=session_token,
    )

    source = _locked(db, DataSource, data_source_id)

    if (
        source is None
        or source.project_id != project_id
        or source.source_type != "postgresql"
        or source.connection_mode != "database"
        or source.is_active is not True
    ):
        _deny()

    workload = _locked(
        db, PostgreSQLProfilingWorkload, workload_id
    )

    _require_active_workload(
        workload,
        workload_id=workload_id,
        project_id=project_id,
        data_source_id=data_source_id,
    )

    evidence = db.scalar(
        select(PostgreSQLProfilingSessionEvidence)
        .where(
            PostgreSQLProfilingSessionEvidence.workload_id
            == workload_id
        )
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
        .with_for_update()
    )

    if evidence is None:
        _deny()

    snapshot = authorize_postgresql_profiling_connection(
        db=db,
        data_source_id=data_source_id,
        username=evidence.source_username,
    )

    revalidate_postgresql_profiling_connection(
        db=db,
        data_source_id=data_source_id,
        snapshot=snapshot,
    )

    _require_evidence_matches(
        evidence, workload, snapshot
    )

    approval = require_postgresql_profiling_account_approval(
        db=db,
        data_source_id=data_source_id,
        snapshot=snapshot,
        username=evidence.source_username,
    )

    protected_password = prepare_postgresql_profiling_credentials(
        data_source_id=data_source_id,
        snapshot=snapshot,
        account_approval=approval,
        username=evidence.source_username,
        password=password,
    )

    verified_at = _verify_termination(
        evidence=evidence,
        snapshot=snapshot,
        password=protected_password,
    )

    require_postgresql_profiling_execution_enabled(settings)

    if _require_admin(
        db=db,
        user_id=user_id,
        data_source_id=data_source_id,
        session_token=session_token,
    ) != (project_id, grant_id):
        _deny()

    return _release_verified_workload(
        db=db,
        workload=workload,
        actor_id=user_id,
        grant_id=grant_id,
        evidence=evidence,
        verified_at=verified_at,
    )


def recover_postgresql_profiling_workload(
    *,
    workload_id: UUID,
    data_source_id: UUID,
    user_id: UUID,
    session_token: SecretStr,
    password: SecretStr,
) -> UUID:
    """Recover one uncertain workload using live termination evidence.

    No caller-supplied evidence, PID, username, destination,
    verification callback or release decision is accepted.
    """

    require_postgresql_profiling_execution_enabled(settings)

    if not all(
        isinstance(value, UUID)
        for value in (
            workload_id, data_source_id, user_id
        )
    ):
        _deny()

    if (
        type(session_token) is not SecretStr
        or len(session_token) == 0
        or type(password) is not SecretStr
        or len(password) == 0
    ):
        _deny()

    def stage(db):
        return _stage_recovery(
            db=db,
            workload_id=workload_id,
            data_source_id=data_source_id,
            user_id=user_id,
            session_token=session_token,
            password=password,
        )

    try:
        return _run_measurement_transaction(
            session_factory=SessionLocal,
            stage=stage,
        )
    except Exception:
        raise PostgreSQLProfilingRecoveryError(
            "Profiling recovery denied or requires investigation."
        ) from None
