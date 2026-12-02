"""Internal, synchronous basic PostgreSQL profiling orchestration.

No API route or runtime activation is provided.

A fresh application session commits admission before source access.
A second transaction verifies durable ownership, locks current security
metadata and persists successful results with workload release.

An exception never proves source termination. Failed or uncertain
execution retains capacity. No automatic retry or administrative
release is performed here.
"""

from datetime import datetime, timezone
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.data_field import DataField
from app.models.data_source import DataSource
from app.models.postgresql_profiling_workload import (
    PostgreSQLProfilingWorkload,
)
from app.models.scan import Scan
from app.models.source_object import SourceObject
from app.services.data_quality_execution_coordinator_transaction import (
    run_coordinator_transaction,
)
from app.services.postgresql_profiling_execution_policy import (
    require_postgresql_profiling_execution_enabled,
)
from app.services.postgresql_profiling_workload_admission import (
    stage_postgresql_profiling_workload,
)
from app.services.postgresql_profiling_request_authorization import (
    authorize_postgresql_basic_profiling_request,
)
from app.services.postgresql_profiling_connection_authorization import (
    authorize_postgresql_profiling_connection,
    revalidate_postgresql_profiling_connection,
)
from app.services.postgresql_profiling_account_approval import (
    require_postgresql_profiling_account_approval,
    validate_postgresql_profiling_account_username,
)
from app.services.postgresql_profiling_credential_handoff import (
    prepare_postgresql_profiling_credentials,
)
from app.connectors.database.postgresql_profiling import (
    profile_postgresql_field,
)
from app.services.postgresql_profiling_persistence import (
    persist_postgresql_field_profile,
)


class PostgreSQLProfilingOrchestrationError(ValueError):
    """Safe internal profiling orchestration failure."""


def _require_transaction(db: Session) -> None:
    if db.new or db.dirty or db.deleted:
        raise PostgreSQLProfilingOrchestrationError(
            "A clean profiling transaction is required."
        )

    connection = db.connection()

    if (
        connection.dialect.name != "postgresql"
        or connection.get_isolation_level() != "READ COMMITTED"
    ):
        raise PostgreSQLProfilingOrchestrationError(
            "Profiling requires PostgreSQL READ COMMITTED."
        )


def _locked(db: Session, model, identity: UUID):
    return db.scalar(
        select(model)
        .where(model.id == identity)
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
        .with_for_update()
    )


def _require_reserved_workload(
    *,
    db: Session,
    workload_id: UUID,
    user_id: UUID,
    data_source_id: UUID,
    scan_id: UUID,
    data_field_id: UUID,
):
    workload = _locked(
        db, PostgreSQLProfilingWorkload, workload_id
    )

    if (
        workload is None
        or workload.id != workload_id
        or workload.actor_user_id != user_id
        or workload.data_source_id != data_source_id
        or workload.scan_id != scan_id
        or workload.data_field_id != data_field_id
        or workload.ownership_state != "reserved"
        or workload.released_at is not None
        or workload.release_reason is not None
        or workload.release_evidence_reference is not None
    ):
        raise PostgreSQLProfilingOrchestrationError(
            "Committed profiling ownership is unavailable."
        )

    return workload


def _require_profile_counts(profile) -> None:
    rows = profile.row_count
    nulls = profile.null_count

    if (
        type(rows) is not int
        or type(nulls) is not int
        or rows < 0
        or not 0 <= nulls <= rows
        or profile.distinct_count is not None
        or profile.minimum_value is not None
        or profile.maximum_value is not None
        or profile.minimum_length is not None
        or profile.maximum_length is not None
    ):
        raise PostgreSQLProfilingOrchestrationError(
            "Invalid basic aggregate profiling result."
        )


def _stage_successful_execution(
    *,
    db: Session,
    workload_id: UUID,
    user_id: UUID,
    data_source_id: UUID,
    scan_id: UUID,
    data_field_id: UUID,
    username: str,
    password: SecretStr,
) -> UUID:
    require_postgresql_profiling_execution_enabled(settings)
    _require_transaction(db)

    with db.no_autoflush:
        # Preserve admission metadata lock ordering.
        source = _locked(db, DataSource, data_source_id)
        scan = _locked(db, Scan, scan_id)
        field = _locked(db, DataField, data_field_id)

        if source is None or scan is None or field is None:
            raise PostgreSQLProfilingOrchestrationError(
                "Profiling metadata is unavailable."
            )

        source_object = _locked(
            db, SourceObject, field.source_object_id
        )

        workload = _require_reserved_workload(
            db=db,
            workload_id=workload_id,
            user_id=user_id,
            data_source_id=data_source_id,
            scan_id=scan_id,
            data_field_id=data_field_id,
        )

        if (
            source_object is None
            or source.project_id != workload.project_id
            or source_object.id != workload.source_object_id
            or source_object.data_source_id != data_source_id
            or field.source_object_id != source_object.id
            or source.connection_mode != "read_only"
        ):
            raise PostgreSQLProfilingOrchestrationError(
                "Profiling ownership metadata changed."
            )

        authorize_postgresql_basic_profiling_request(
            db=db,
            user_id=user_id,
            data_source_id=data_source_id,
            scan_id=scan_id,
            data_field_id=data_field_id,
        )

        snapshot = authorize_postgresql_profiling_connection(
            db=db,
            data_source_id=data_source_id,
            username=username,
        )

        revalidate_postgresql_profiling_connection(
            db=db,
            data_source_id=data_source_id,
            snapshot=snapshot,
        )

        approval = require_postgresql_profiling_account_approval(
            db=db,
            data_source_id=data_source_id,
            snapshot=snapshot,
            username=username,
        )

        protected_password = (
            prepare_postgresql_profiling_credentials(
                data_source_id=data_source_id,
                snapshot=snapshot,
                account_approval=approval,
                username=username,
                password=password,
            )
        )

        # Final policy and request check before source access.
        require_postgresql_profiling_execution_enabled(settings)

        authorize_postgresql_basic_profiling_request(
            db=db,
            user_id=user_id,
            data_source_id=data_source_id,
            scan_id=scan_id,
            data_field_id=data_field_id,
        )

        profile = profile_postgresql_field(
            config=snapshot.config,
            schema_name=source_object.schema_name,
            object_name=source_object.object_name,
            field_name=field.field_name,
            include_distinct=False,
            statement_timeout_ms=30000,
            tls_binding=snapshot.tls_binding,
            protected_password=protected_password,
        )

        # A normal connector return occurs after its connection
        # and cursor contexts have closed. Exceptions do not
        # establish termination and must never release ownership.
        _require_profile_counts(profile)

        result = persist_postgresql_field_profile(
            db=db,
            scan_id=scan_id,
            data_field_id=data_field_id,
            profile=profile,
        )

        if not isinstance(result.id, UUID):
            raise PostgreSQLProfilingOrchestrationError(
                "Profiling result identity is unavailable."
            )

        workload.ownership_state = "released"
        workload.released_at = datetime.now(timezone.utc)
        workload.release_reason = "aggregate_profile_completed"
        workload.release_evidence_reference = (
            f"profiling_result:{result.id}"
        )

        db.flush()

        # Do not complete a potentially multi-field scan here.
        return result.id


def execute_basic_postgresql_profiling(
    *,
    user_id: UUID,
    data_source_id: UUID,
    scan_id: UUID,
    data_field_id: UUID,
    username: str,
    password: SecretStr,
) -> UUID:
    """Execute one admitted field measurement.

    The internal caller must establish authenticated actor identity.
    No caller-provided workload, approval or connection snapshot
    is accepted. Independent application sessions own transactions.

    Reserved ownership remains active after any uncertain outcome.
    The caller must not automatically retry a failed execution.
    """
    require_postgresql_profiling_execution_enabled(settings)

    if not all(
        isinstance(value, UUID)
        for value in (
            user_id, data_source_id, scan_id, data_field_id
        )
    ):
        raise PostgreSQLProfilingOrchestrationError(
            "Invalid profiling request identity."
        )

    validate_postgresql_profiling_account_username(username)

    if type(password) is not SecretStr or len(password) == 0:
        raise PostgreSQLProfilingOrchestrationError(
            "Protected profiling credentials are required."
        )

    def admit(db):
        _require_transaction(db)

        return stage_postgresql_profiling_workload(
            db=db,
            user_id=user_id,
            data_source_id=data_source_id,
            scan_id=scan_id,
            data_field_id=data_field_id,
        )

    try:
        workload_id = run_coordinator_transaction(
            session_factory=SessionLocal,
            stage=admit,
        )
    except Exception:
        raise PostgreSQLProfilingOrchestrationError(
            "Profiling admission failed or requires investigation."
        ) from None

    if not isinstance(workload_id, UUID):
        raise PostgreSQLProfilingOrchestrationError(
            "Committed profiling identity is unavailable."
        )

    def execute(db):
        return _stage_successful_execution(
            db=db,
            workload_id=workload_id,
            user_id=user_id,
            data_source_id=data_source_id,
            scan_id=scan_id,
            data_field_id=data_field_id,
            username=username,
            password=password,
        )

    try:
        return run_coordinator_transaction(
            session_factory=SessionLocal,
            stage=execute,
        )
    except Exception:
        # Never release ownership in a failure handler.
        # Reserved ownership continues consuming capacity.
        # Commit uncertainty requires independent investigation.
        raise PostgreSQLProfilingOrchestrationError(
            "Profiling outcome requires investigation."
        ) from None
