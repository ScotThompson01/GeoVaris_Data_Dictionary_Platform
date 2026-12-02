"""Internal PostgreSQL profiling workload admission.

Not an execution token or source-connection authorization.

The caller owns the transaction and must roll back on every error.
No runtime routes or source measurements are connected here.
"""

from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.data_source import DataSource
from app.models.scan import Scan
from app.models.source_object import SourceObject
from app.models.data_field import DataField
from app.models.postgresql_profiling_workload import (
    PostgreSQLProfilingWorkload,
)
from app.services.data_quality_execution_admission_capacity import (
    require_locked_execution_capacity,
)
from app.services.data_quality_execution_capacity_policy import (
    require_execution_capacity_configuration,
)
from app.services.postgresql_profiling_execution_policy import (
    require_postgresql_profiling_execution_enabled,
)
from app.services.postgresql_profiling_request_authorization import (
    authorize_postgresql_basic_profiling_request,
)


class PostgreSQLProfilingWorkloadAdmissionError(ValueError):
    """Profiling workload admission is unavailable."""


def stage_postgresql_profiling_workload(
    *,
    db: Session,
    user_id: UUID,
    data_source_id: UUID,
    scan_id: UUID,
    data_field_id: UUID,
) -> UUID:
    """Stage a reservation using shared installation/source capacity.

    This function requires a clean caller-owned PostgreSQL transaction
    using READ COMMITTED isolation.

    Capacity locks must remain held until commit or rollback.
    Successful staging is not permission to contact the source.

    The caller must independently satisfy current connection,
    TLS, account approval and credential authorization requirements
    before any eventual source execution.
    """
    require_postgresql_profiling_execution_enabled(settings)
    installation_limit = require_execution_capacity_configuration(settings)

    if not all(
        isinstance(value, UUID)
        for value in (user_id, data_source_id, scan_id, data_field_id)
    ):
        raise PostgreSQLProfilingWorkloadAdmissionError(
            "Invalid profiling workload identity."
        )

    if db.new or db.dirty or db.deleted:
        raise PostgreSQLProfilingWorkloadAdmissionError(
            "Profiling admission requires a clean transaction."
        )

    connection = db.connection()

    if (
        connection.dialect.name != "postgresql"
        or connection.get_isolation_level() != "READ COMMITTED"
    ):
        raise PostgreSQLProfilingWorkloadAdmissionError(
            "Profiling admission requires PostgreSQL READ COMMITTED."
        )

    with db.no_autoflush:
        # Authorize before taking shared capacity locks.
        authorize_postgresql_basic_profiling_request(
            db=db,
            user_id=user_id,
            data_source_id=data_source_id,
            scan_id=scan_id,
            data_field_id=data_field_id,
        )

        installation, source_control = require_locked_execution_capacity(
            db,
            data_source_id=data_source_id,
            installation_limit=installation_limit,
        )

        if (
            not isinstance(installation.id, UUID)
            or not isinstance(source_control.id, UUID)
            or installation.id == source_control.id
        ):
            raise PostgreSQLProfilingWorkloadAdmissionError(
                "Invalid profiling capacity controls."
            )

        # Refresh and lock metadata in deterministic order.
        def locked(model, identity):
            return db.scalar(
                select(model)
                .where(model.id == identity)
                .execution_options(
                    populate_existing=True,
                    autoflush=False,
                )
                .with_for_update()
            )

        source = locked(DataSource, data_source_id)
        scan = locked(Scan, scan_id)
        field = locked(DataField, data_field_id)

        if (
            source is None
            or scan is None
            or field is None
            or not isinstance(source.project_id, UUID)
            or not isinstance(field.source_object_id, UUID)
        ):
            raise PostgreSQLProfilingWorkloadAdmissionError(
                "Profiling workload metadata is unavailable."
            )

        source_object = locked(SourceObject, field.source_object_id)

        if (
            source.id != data_source_id
            or source.source_type != "postgresql"
            or source.is_active is not True
            or scan.id != scan_id
            or scan.data_source_id != data_source_id
            or scan.scan_type != "basic_profile"
            or scan.status != "running"
            or field.id != data_field_id
            or source_object is None
            or source_object.id != field.source_object_id
            or source_object.data_source_id != data_source_id
        ):
            raise PostgreSQLProfilingWorkloadAdmissionError(
                "Profiling workload metadata changed."
            )

        # Reapply the existing request authorization after locking.
        authorize_postgresql_basic_profiling_request(
            db=db,
            user_id=user_id,
            data_source_id=data_source_id,
            scan_id=scan_id,
            data_field_id=data_field_id,
        )

        existing = db.scalar(
            select(PostgreSQLProfilingWorkload.id)
            .where(
                PostgreSQLProfilingWorkload.data_field_id == data_field_id,
                (
                    PostgreSQLProfilingWorkload.ownership_state.in_(
                        ("reserved", "unresolved")
                    )
                    | (PostgreSQLProfilingWorkload.scan_id == scan_id)
                ),
            )
            .limit(1)
        )

        if existing is not None:
            raise PostgreSQLProfilingWorkloadAdmissionError(
                "A duplicate profiling workload exists."
            )

        workload_id = uuid4()

        db.add(
            PostgreSQLProfilingWorkload(
                id=workload_id,
                project_id=source.project_id,
                data_source_id=data_source_id,
                scan_id=scan_id,
                source_object_id=source_object.id,
                data_field_id=data_field_id,
                actor_user_id=user_id,
                ownership_state="reserved",
            )
        )
        db.flush()

    return workload_id
