"""Transactional discovery of registered project files.

Internal service. The caller must own a clean database transaction,
supply an authenticated actor and use a trusted deployment root.

PostgreSQL row locking serializes cooperating registration changes
and trusted discovery operations.

No commit, source modification or historical activation occurs here.
"""

from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.data_field import DataField
from app.models.file_source_registration import FileSourceRegistration
from app.models.profiling_result import ProfilingResult
from app.models.scan import Scan

from app.services.project_authorization import require_project_access
from app.services.file_source_registration import (
    build_registered_file_binding,
)
from app.services.verified_file_reading import acquire_verified_file
from app.services.revision_aware_file_scope import (
    build_revision_aware_file_scope,
)
from app.services.captured_file_processing import (
    process_captured_file,
)
from app.services.discovery_persistence import (
    persist_discovered_object,
)


class TrustedFileDiscoveryError(ValueError):
    """Trusted discovery could not be safely completed."""


def stage_trusted_file_discovery(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    base_root: Path,
) -> Scan:
    """Stage metadata and profiles in one caller-owned transaction.

    The caller must roll back on every failure and commit only
    after successful completion.

    This service is not exposed through an API.
    """

    if (
        not isinstance(user_id, UUID)
        or not isinstance(data_source_id, UUID)
    ):
        raise TrustedFileDiscoveryError(
            "Invalid discovery identity."
        )

    if db.get_bind().dialect.name != "postgresql":
        raise TrustedFileDiscoveryError(
            "Trusted discovery requires PostgreSQL transaction locking."
        )

    source = db.scalar(
        select(DataSource)
        .where(DataSource.id == data_source_id)
        .execution_options(populate_existing=True)
    )

    if source is None:
        raise TrustedFileDiscoveryError(
            "Data source unavailable."
        )

    project_id = source.project_id

    require_project_access(
        db,
        user_id=user_id,
        project_id=project_id,
    )

    source = db.scalar(
        select(DataSource)
        .where(DataSource.id == data_source_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if source is None or source.project_id != project_id:
        raise TrustedFileDiscoveryError(
            "Data source unavailable."
        )

    require_project_access(
        db,
        user_id=user_id,
        project_id=project_id,
    )

    try:
        registration = db.get(
            FileSourceRegistration,
            source.id,
            populate_existing=True,
        )

        binding = build_registered_file_binding(
            source, registration
        )

        revision = registration.registration_revision

        captured = acquire_verified_file(
            base_root,
            binding,
            binding.registered_file_name,
        )

        scope = build_revision_aware_file_scope(
            source,
            registration,
            captured,
        )

        if scope.registration_revision != revision:
            raise TrustedFileDiscoveryError(
                "Registration revision changed."
            )

        processed = process_captured_file(captured)

        if not processed:
            raise TrustedFileDiscoveryError(
                "No verified objects discovered."
            )

        scan = Scan(
            data_source_id=source.id,
            scan_type="metadata",
            status="running",
            started_at=datetime.now(timezone.utc),
            connector_version="captured-file-1.0.0",
        )

        db.add(scan)
        db.flush()

        for item in processed:
            source_object = persist_discovered_object(
                db=db,
                data_source=source,
                discovered=item.discovered,
            )

            fields = db.scalars(
                select(DataField).where(
                    DataField.source_object_id == source_object.id
                )
            ).all()

            fields_by_name = {
                field.field_name: field
                for field in fields
            }

            for profile in item.profiles:
                field = fields_by_name.get(profile.field_name)

                if field is None or field.id is None:
                    raise TrustedFileDiscoveryError(
                        "Discovered field could not be reconciled."
                    )

                db.add(
                    ProfilingResult(
                        scan_id=scan.id,
                        data_field_id=field.id,
                        row_count=profile.row_count,
                        null_count=profile.null_count,
                        null_percentage=profile.null_percentage,
                        distinct_count=profile.distinct_count,
                        distinct_percentage=profile.distinct_percentage,
                        minimum_value=profile.minimum_value,
                        maximum_value=profile.maximum_value,
                        minimum_length=profile.minimum_length,
                        maximum_length=profile.maximum_length,
                    )
                )

        current = db.get(
            FileSourceRegistration,
            source.id,
            populate_existing=True,
        )

        current_binding = build_registered_file_binding(
            source, current
        )

        if (
            current.registration_revision != revision
            or current_binding != binding
        ):
            raise TrustedFileDiscoveryError(
                "Registration changed during discovery."
            )

        scan.status = "completed"
        scan.completed_at = datetime.now(timezone.utc)
        scan.error_message = None

        db.flush()

        return scan

    except TrustedFileDiscoveryError:
        raise

    except Exception:
        raise TrustedFileDiscoveryError(
            "Trusted file discovery could not be completed."
        ) from None
