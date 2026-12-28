"""Internal PostgreSQL metadata staging with controlled history.

Approved identity must be independently supplied by trusted deployment
code. This is not a request model or an approval loader. Completeness
is not asserted. Caller owns the outer transaction and must commit
only on success, or roll back on any failure.
"""

from app.services.schema_discovery_integration import (
    stage_discovery_history,
)

from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import PostgreSQLConnectionIdentity
from app.models.project_access import ProjectAccess
from app.models.scan import Scan
from app.models.source_object import SourceObject
from app.services.database_scope_verification import build_postgresql_registered_scope
from app.services.discovery_persistence import persist_discovered_object
from app.services.project_authorization import require_data_source_connection_manager
from app.services.protected_metadata_adapter import normalize_protected_metadata
from app.services.protected_postgresql_discovery import observe_protected_postgresql
from app.services.trusted_database_verification import (
    ApprovedDatabaseIdentity,
    ApprovedMetadataInventory,
    verify_database_observation,
)
from app.services.database_scope_verification import (
    DatabaseSessionScopeEvidence,
)
from app.services.database_discovery_approval import (
    DatabaseDiscoveryApproval,
    load_database_discovery_approval,
)
from app.services.technical_metadata_approval import (
    ApprovedTechnicalField,
    verify_technical_field,
)


class TrustedDatabasePersistenceError(ValueError):
    """Sanitized draft persistence failure."""


def _require(condition):
    if not condition:
        raise TrustedDatabasePersistenceError(
            "Protected draft discovery requirements not met."
        )


def _verify_technical_approval(approval, normalized):
    """Compare every approved technical field before staging."""

    _require(type(approval.format_version) is int)
    _require(type(approval.technical_fields) is tuple)

    _require(approval.format_version == 2)

    expected = {}

    for entry in approval.technical_fields:
        _require(type(entry) is tuple and len(entry) == 3)

        schema, name, technical = entry

        _require(type(schema) is str and bool(schema))
        _require(type(name) is str and bool(name))
        _require(type(technical) is ApprovedTechnicalField)

        key = (schema, name, technical.name)

        _require(key not in expected)
        expected[key] = technical

    _require(bool(expected))
    _require(len(expected) == normalized.field_count)

    for obj in normalized.objects:
        for observed in obj.fields:
            key = (
                obj.schema_name,
                obj.object_name,
                observed.field_name,
            )

            _require(key in expected)

            verify_technical_field(
                approved=expected.pop(key),
                observed=observed,
                source_type="postgresql",
            )

    _require(not expected)


def _lock_postgresql_management_grant(
    db: Session,
    *,
    user_id: UUID,
    project_id: UUID,
) -> None:
    """Revalidate and lock the management grant before metadata writes.

    The caller owns the outer transaction. PostgreSQL retains this
    shared row lock through savepoint release until the outer
    transaction commits or rolls back.

    A concurrent update or deletion of the grant must serialize
    against this operation.
    """

    grant_id = db.scalar(
        select(ProjectAccess.id)
        .where(
            ProjectAccess.user_id == user_id,
            ProjectAccess.project_id == project_id,
            ProjectAccess.can_manage_data_source_connections.is_(True),
        )
        .with_for_update(read=True)
        .execution_options(autoflush=False)
    )

    if grant_id is None:
        raise HTTPException(
            status_code=403,
            detail="Data source connection management permission required.",
        )


def _stage_postgresql_transaction(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    username: str,
    password: SecretStr,
    approved_identity: ApprovedDatabaseIdentity,
    approved_inventory: ApprovedMetadataInventory | None = None,
    deployment_approval: DatabaseDiscoveryApproval | None = None,
    record_history: bool = False,
) -> Scan:
    """Stage non-destructive draft metadata in a caller-owned transaction.

    No deletions, profiling, commits or external API wiring.
    A clean session is required. Source and registration locks are held
    until the caller ends the outer PostgreSQL transaction.
    """

    _require(type(user_id) is UUID)
    _require(type(data_source_id) is UUID)
    _require(type(approved_identity) is ApprovedDatabaseIdentity)
    _require(approved_identity.data_source_id == data_source_id)
    _require(approved_identity.source_type == "postgresql")

    _require(
        type(username) is str
        and username == approved_identity.principal
    )

    _require(type(password) is SecretStr and len(password) > 0)
    _require(db.get_bind().dialect.name == "postgresql")

    _require(
        not db.in_transaction()
        and not db.new
        and not db.dirty
        and not db.deleted
    )

    started = datetime.now(timezone.utc)

    try:
        with db.begin_nested():
            _require(type(record_history) is bool)

            if record_history:
                _require(deployment_approval is not None)
                _require(approved_inventory is not None)
                _require(deployment_approval.format_version == 2)
                _require(bool(deployment_approval.technical_fields))

            observation_options = {}

            if deployment_approval is not None:
                _require(
                    type(deployment_approval)
                    is DatabaseDiscoveryApproval
                )
                _require(approved_inventory is not None)
                _require(
                    deployment_approval.identity == approved_identity
                )
                _require(
                    deployment_approval.inventory == approved_inventory
                )
                _require(
                    deployment_approval.identity.source_type
                    == "postgresql"
                )

            if approved_inventory is not None:
                _require(
                    type(approved_inventory)
                    is ApprovedMetadataInventory
                )

                observation_options["capture_visible_schemas"] = True

            observation = observe_protected_postgresql(
                db,
                user_id=user_id,
                data_source_id=data_source_id,
                username=username,
                password=password,
                **observation_options,
            )

            source = db.scalar(
                select(DataSource)
                .where(DataSource.id == data_source_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )

            _require(source is not None)

            require_data_source_connection_manager(
                db,
                user_id=user_id,
                project_id=source.project_id,
            )

            identity = db.scalar(
                select(PostgreSQLConnectionIdentity)
                .where(
                    PostgreSQLConnectionIdentity.data_source_id
                    == data_source_id
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )

            registration = build_postgresql_registered_scope(
                source,
                identity,
            )

            _require(registration == observation.registration)

            expected = approved_identity

            _require(
                expected.project_id == registration.project_id
                and type(expected.connection_revision) is int
                and expected.connection_revision
                    == registration.connection_revision
                and expected.trust_fingerprint
                    == registration.trust_fingerprint
                and expected.principal == observation.principal
                and expected.server_identity
                    == observation.server_identity
                and expected.database_identity
                    == observation.database_identity
            )

            normalized = normalize_protected_metadata(observation)

            _require(normalized.source_type == "postgresql")

            _require(
                normalized.history_eligible is False
                and bool(normalized.objects)
            )

            if approved_inventory is not None:
                _require(
                    type(observation.visible_schemas) is tuple
                )

                evidence = DatabaseSessionScopeEvidence(
                    source_type=registration.source_type,
                    host=registration.host,
                    port=registration.port,
                    database_name=registration.database_name,
                    principal=observation.principal,
                    server_identity=observation.server_identity,
                    database_identity=observation.database_identity,
                    server_ip=observation.server_ip,
                    trust_fingerprint=registration.trust_fingerprint,
                    approved_ip=observation.server_ip,
                    visibility_policy_id=expected.visibility_policy_id,
                    visibility_policy_revision=(
                        expected.visibility_policy_revision
                    ),
                    connection_revision=registration.connection_revision,
                    data_source_id=data_source_id,
                )

                verified = verify_database_observation(
                    registration=registration,
                    evidence=evidence,
                    approved_identity=expected,
                    approved_inventory=approved_inventory,
                    observed_schemas=observation.visible_schemas,
                    observed_objects=normalized.inventory,
                )

                _require(verified.history_eligible is False)

            if deployment_approval is not None:
                _verify_technical_approval(
                    deployment_approval,
                    normalized,
                )

            # Reject namespace ambiguity rather than create a duplicate
            # alongside an existing catalog-qualified dictionary record.

            for item in normalized.objects:
                conflicts = db.scalars(
                    select(SourceObject).where(
                        SourceObject.data_source_id == data_source_id,
                        SourceObject.schema_name == item.schema_name,
                        SourceObject.object_name == item.object_name,
                        SourceObject.catalog_name.is_not(None),
                    )
                ).all()

                _require(not conflicts)

            # Revalidate the current permission immediately before
            # the first metadata write and retain the grant lock
            # until the caller completes the outer transaction.
            _lock_postgresql_management_grant(
                db,
                user_id=user_id,
                project_id=source.project_id,
            )

            scan = Scan(
                data_source_id=data_source_id,
                scan_type="metadata",
                status="running",
                started_at=started,
                connector_version=(
                    "protected-postgresql-verified-1.0"
                    if approved_inventory is not None
                    else "protected-postgresql-draft-1.0"
                ),
            )

            db.add(scan)
            db.flush()

            for item in normalized.objects:
                persist_discovered_object(
                    db,
                    source,
                    item.to_discovered_object(),
                    preserve_omitted_metadata=True,
                )

            scan.status = "completed"
            scan.completed_at = datetime.now(timezone.utc)

            db.flush()

            if record_history:
                _require(
                    verified.object_count == len(normalized.objects)
                    and verified.field_count == normalized.field_count
                    and verified.inventory_revision
                    == approved_inventory.inventory_revision
                )

                stage_discovery_history(
                    db,
                    scan,
                    tuple(
                        item.to_discovered_object()
                        for item in normalized.objects
                    ),
                    verified_scope_id=verified.scope.scope_id,
                )

                db.flush()

        return scan

    except (HTTPException, TrustedDatabasePersistenceError):
        db.rollback()
        raise

    except Exception:
        db.rollback()

        raise TrustedDatabasePersistenceError(
            "Protected draft discovery failed."
        ) from None



def stage_trusted_postgresql_discovery(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    username: str,
    password: SecretStr,
    approved_identity: ApprovedDatabaseIdentity,
    approved_inventory: ApprovedMetadataInventory | None = None,
    deployment_approval: DatabaseDiscoveryApproval | None = None,
) -> Scan:
    """Stage draft metadata without historical snapshot creation."""

    return _stage_postgresql_transaction(
        db,
        user_id=user_id,
        data_source_id=data_source_id,
        username=username,
        password=password,
        approved_identity=approved_identity,
        approved_inventory=approved_inventory,
        deployment_approval=deployment_approval,
        record_history=False,
    )


def stage_verified_postgresql_discovery(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    username: str,
    password: SecretStr,
    record_history: bool = False,
) -> Scan:
    """Stage metadata using deployment-approved identity and inventory.

    The caller cannot provide expected identity, inventory, approval
    path or approval digest through this interface.

    History requires explicit opt-in. The caller owns the transaction.
    """

    _require(type(user_id) is UUID)
    _require(type(data_source_id) is UUID)
    _require(type(password) is SecretStr and len(password) > 0)

    _require(
        not db.in_transaction()
        and not db.new
        and not db.dirty
        and not db.deleted
    )

    try:
        approval = load_database_discovery_approval(
            data_source_id=data_source_id,
        )

        _require(type(record_history) is bool)

        stage = (
            _stage_postgresql_transaction
            if record_history
            else stage_trusted_postgresql_discovery
        )

        history_options = (
            {"record_history": True} if record_history else {}
        )

        scan = stage(
            db,
            user_id=user_id,
            data_source_id=data_source_id,
            username=username,
            password=password,
            approved_identity=approval.identity,
            approved_inventory=approval.inventory,
            deployment_approval=approval,
            **history_options,
        )

        # Re-read the pinned deployment approval before returning.
        # The outer transaction remains under caller control.

        current = load_database_discovery_approval(
            data_source_id=data_source_id,
        )

        _require(current == approval)

        return scan

    except (HTTPException, TrustedDatabasePersistenceError):
        db.rollback()
        raise

    except Exception:
        db.rollback()

        raise TrustedDatabasePersistenceError(
            "Verified PostgreSQL discovery failed."
        ) from None
