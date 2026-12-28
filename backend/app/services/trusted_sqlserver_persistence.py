"""Internal trusted SQL Server metadata persistence.

The platform caller owns the outer transaction and must commit
only after successful staging and any final authorization checks.

History requires explicit opt-in. No source writes, automatic commits,
profiling or API activation are performed here.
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
from app.models.scan import Scan
from app.models.source_object import SourceObject
from app.models.sqlserver_connection_identity import (
    SQLServerConnectionIdentity,
)

from app.services.database_discovery_approval import (
    load_sqlserver_discovery_approval,
)
from app.services.discovery_persistence import (
    persist_discovered_object,
)
from app.services.project_authorization import (
    require_data_source_connection_manager,
)
from app.services.protected_metadata_adapter import (
    normalize_protected_metadata,
)
from app.services.protected_sqlserver_discovery import (
    observe_protected_sqlserver,
)
from app.services.sqlserver_registered_scope import (
    build_sqlserver_registered_scope,
)
from app.services.sqlserver_session_evidence import (
    build_sqlserver_session_evidence,
)
from app.services.trusted_database_verification import (
    load_sqlserver_deployment_policy,
    verify_database_observation,
)


from app.services.technical_metadata_approval import (
    ApprovedTechnicalField,
    verify_technical_field,
)


class TrustedSQLServerPersistenceError(ValueError):
    """Sanitized SQL Server persistence failure."""


def _require(condition: bool) -> None:
    if not condition:
        raise TrustedSQLServerPersistenceError(
            "Trusted SQL Server persistence requirements not met."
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
                source_type="sql_server",
            )

    _require(not expected)


def _reject_catalog_conflicts(
    db: Session,
    source_id: UUID,
    objects: tuple,
) -> None:
    """Prevent parallel catalog-qualified dictionary identities."""

    for item in objects:
        conflicts = db.scalars(
            select(SourceObject.id)
            .where(
                SourceObject.data_source_id == source_id,
                SourceObject.schema_name == item.schema_name,
                SourceObject.object_name == item.object_name,
                SourceObject.catalog_name.is_not(None),
            )
            .limit(1)
        ).all()

        _require(not conflicts)


def stage_verified_sqlserver_discovery(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    username: str,
    password: SecretStr,
    record_history: bool = False,
) -> Scan:
    """Stage approved SQL Server dictionary metadata.

    Approval and deployment policy originate from trusted
    server-side configuration.

    The caller must supply a clean platform session and owns
    completion of the outer transaction.
    """

    _require(type(record_history) is bool)
    _require(type(user_id) is UUID)
    _require(type(data_source_id) is UUID)

    _require(
        type(username) is str
        and bool(username)
        and username == username.strip()
    )

    _require(
        type(password) is SecretStr
        and len(password) > 0
    )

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

            source = db.scalar(
                select(DataSource)
                .where(DataSource.id == data_source_id)
                .with_for_update()
                .execution_options(
                    populate_existing=True,
                    autoflush=False,
                )
            )

            _require(source is not None)
            _require(source.id == data_source_id)
            _require(source.source_type == "sql_server")
            _require(source.connection_mode == "database")
            _require(source.is_active is True)

            require_data_source_connection_manager(
                db,
                user_id=user_id,
                project_id=source.project_id,
            )

            identity = db.scalar(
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
            )

            registration = build_sqlserver_registered_scope(
                source,
                identity,
            )

            approval = load_sqlserver_discovery_approval(
                data_source_id=data_source_id,
            )

            expected = approval.identity

            _require(expected.source_type == "sql_server")
            _require(expected.project_id == source.project_id)
            _require(expected.data_source_id == source.id)
            _require(expected.principal == username)

            _require(
                expected.connection_revision
                == registration.connection_revision
            )

            _require(
                expected.trust_fingerprint
                == registration.trust_fingerprint
            )

            policy = load_sqlserver_deployment_policy()

            _require(policy.enabled is True)
            _require(policy.encryption_mode == "strict")

            observation = observe_protected_sqlserver(
                db,
                user_id=user_id,
                data_source_id=data_source_id,
                username=username,
                password=password,
                policy=policy,
                capture_visible_schemas=True,
            )

            _require(observation.history_eligible is False)
            _require(type(observation.visible_schemas) is tuple)
            _require(bool(observation.visible_schemas))

            evidence = build_sqlserver_session_evidence(
                registration=registration,
                observation=observation,
                approved_identity=expected,
            )

            normalized = normalize_protected_metadata(
                observation
            )

            _require(normalized.source_type == "sql_server")
            _require(normalized.history_eligible is False)
            _require(bool(normalized.objects))
            _require(normalized.field_count > 0)

            verified = verify_database_observation(
                registration=registration,
                evidence=evidence,
                approved_identity=expected,
                approved_inventory=approval.inventory,
                observed_schemas=observation.visible_schemas,
                observed_objects=normalized.inventory,
            )

            _require(verified.history_eligible is False)

            _require(
                verified.object_count == len(normalized.objects)
                and verified.field_count == normalized.field_count
            )

            _require(
                verified.inventory_revision
                == approval.inventory.inventory_revision
            )

            _verify_technical_approval(approval, normalized)

            _reject_catalog_conflicts(
                db,
                data_source_id,
                normalized.objects,
            )

            require_data_source_connection_manager(
                db,
                user_id=user_id,
                project_id=source.project_id,
            )

            scan = Scan(
                data_source_id=data_source_id,
                scan_type="metadata",
                status="running",
                started_at=started,
                connector_version="protected-sqlserver-verified-1.0",
            )

            db.add(scan)
            db.flush()

            for item in normalized.objects:

                discovered = item.to_discovered_object()

                _require(discovered.catalog_name is None)
                _require(
                    discovered.schema_name == item.schema_name
                    and discovered.object_name == item.object_name
                )

                persist_discovered_object(
                    db,
                    source,
                    discovered,
                    preserve_omitted_metadata=True,
                )

            db.flush()

            current_approval = load_sqlserver_discovery_approval(
                data_source_id=data_source_id,
            )

            _require(current_approval == approval)

            current_policy = load_sqlserver_deployment_policy()

            _require(current_policy == policy)

            require_data_source_connection_manager(
                db,
                user_id=user_id,
                project_id=source.project_id,
            )

            scan.status = "completed"
            scan.completed_at = datetime.now(timezone.utc)

            db.flush()

            if record_history:
                _require(approval.format_version == 2)
                _require(bool(approval.technical_fields))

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

    except (HTTPException, TrustedSQLServerPersistenceError):
        db.rollback()
        raise

    except Exception:
        db.rollback()

        raise TrustedSQLServerPersistenceError(
            "Trusted SQL Server discovery staging failed."
        ) from None
