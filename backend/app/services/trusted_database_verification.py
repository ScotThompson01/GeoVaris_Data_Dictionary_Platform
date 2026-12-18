"""Internal database identity and inventory verification.

Expected evidence must be independently approved by a trusted
deployment administrator. Never derive it from the observation
being verified or from an HTTP request.

Verification here is necessary but not sufficient for history.
This module does not authorize callers, connect to sources,
persist metadata, or activate historical snapshots.
"""

from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID
import os
import re

from app.services.database_scope_verification import (
    RegisteredDatabaseScope,
    DatabaseSessionScopeEvidence,
    VerifiedDatabaseScope,
    build_database_scope,
)
from app.services.sqlserver_protected_connection import (
    SQLServerDeploymentPolicy,
    parse_destinations,
    parse_networks,
)


MAX_OBJECTS = 10000
MAX_FIELDS = 250000


class TrustedDatabaseVerificationError(ValueError):
    """Sanitized verification failure."""


def _require(condition: bool) -> None:
    if not condition:
        raise TrustedDatabaseVerificationError(
            "Trusted database verification requirements not met."
        )


def _text(value, maximum=255):
    return (
        type(value) is str
        and 0 < len(value) <= maximum
        and value == value.strip()
        and all(ord(c) >= 32 and ord(c) != 127 for c in value)
    )


def _positive(value):
    return type(value) is int and value > 0


def _fingerprint(value):
    return (
        type(value) is str
        and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    )


@dataclass(frozen=True)
class InventoryField:
    name: str = field(repr=False)
    ordinal: int


@dataclass(frozen=True)
class InventoryObject:
    schema: str = field(repr=False)
    name: str = field(repr=False)
    object_type: str
    fields: tuple[InventoryField, ...] = field(repr=False)


@dataclass(frozen=True)
class ApprovedDatabaseIdentity:
    project_id: UUID
    data_source_id: UUID
    source_type: str
    connection_revision: int
    principal: str = field(repr=False)
    server_identity: str = field(repr=False)
    database_identity: str = field(repr=False)
    trust_fingerprint: str = field(repr=False)
    visibility_policy_id: str = field(repr=False)
    visibility_policy_revision: int


@dataclass(frozen=True)
class ApprovedMetadataInventory:
    data_source_id: UUID
    connection_revision: int
    visibility_policy_id: str = field(repr=False)
    visibility_policy_revision: int
    inventory_revision: int
    schemas: tuple[str, ...] = field(repr=False)
    objects: tuple[InventoryObject, ...] = field(repr=False)


@dataclass(frozen=True)
class DatabaseVerificationResult:
    scope: VerifiedDatabaseScope
    inventory_revision: int
    object_count: int
    field_count: int

    # This foundation cannot activate history.
    history_eligible: bool = field(
        default=False,
        init=False,
    )


def load_sqlserver_deployment_policy() -> SQLServerDeploymentPolicy:
    """Read deployment policy from server process environment.

    The environment and certificate directory must be controlled
    by the deployment administrator. This is not a request model.
    """

    try:
        enabled = os.environ.get(
            "GEOVARIS_SQLSERVER_DISCOVERY_ENABLED",
            "false",
        )

        _require(enabled in ("true", "false"))

        destinations = os.environ.get(
            "GEOVARIS_SQLSERVER_ALLOWED_DESTINATIONS", ""
        )

        networks = os.environ.get(
            "GEOVARIS_SQLSERVER_ALLOWED_IP_NETWORKS", ""
        )

        certificate = os.environ.get(
            "GEOVARIS_SQLSERVER_CERTIFICATE_PATH", ""
        )

        mode = os.environ.get(
            "GEOVARIS_SQLSERVER_ENCRYPTION_MODE",
            "strict",
        )

        _require(mode in ("strict", "mandatory"))

        path = Path(certificate)

        if enabled == "true":
            _require(bool(destinations))
            _require(bool(networks))
            _require(bool(certificate))
            _require(path.is_absolute())
            _require(path.is_file())

            parse_destinations(destinations)
            parse_networks(networks)

        return SQLServerDeploymentPolicy(
            enabled=enabled == "true",
            allowed_destinations=destinations,
            allowed_ip_networks=networks,
            certificate_path=path,
            encryption_mode=mode,
        )

    except TrustedDatabaseVerificationError:
        raise

    except Exception:
        raise TrustedDatabaseVerificationError(
            "Trusted SQL Server deployment policy is unavailable."
        ) from None


def _inventory_map(objects, schemas, source_type):
    _require(type(objects) is tuple)
    _require(len(objects) <= MAX_OBJECTS)

    allowed_types = {"table", "view"}

    if source_type == "postgresql":
        allowed_types.add("materialized_view")

    result = {}
    field_count = 0

    for obj in objects:
        _require(type(obj) is InventoryObject)
        _require(_text(obj.schema))
        _require(_text(obj.name))
        _require(obj.schema in schemas)
        _require(obj.object_type in allowed_types)

        key = (obj.schema, obj.name)

        _require(key not in result)
        _require(type(obj.fields) is tuple)
        _require(len(obj.fields) > 0)

        field_count += len(obj.fields)
        _require(field_count <= MAX_FIELDS)

        names = set()
        ordinals = set()
        fields = set()

        for item in obj.fields:
            _require(type(item) is InventoryField)
            _require(_text(item.name))
            _require(_positive(item.ordinal))
            _require(item.name not in names)
            _require(item.ordinal not in ordinals)

            names.add(item.name)
            ordinals.add(item.ordinal)
            fields.add((item.name, item.ordinal))

        result[key] = (
            obj.object_type,
            frozenset(fields),
        )

    return result, field_count


def verify_database_observation(
    *,
    registration: RegisteredDatabaseScope,
    evidence: DatabaseSessionScopeEvidence,
    approved_identity: ApprovedDatabaseIdentity,
    approved_inventory: ApprovedMetadataInventory,
    observed_schemas: tuple[str, ...],
    observed_objects: tuple[InventoryObject, ...],
) -> DatabaseVerificationResult:
    """Reconcile independently approved and observed evidence.

    Caller responsibilities include obtaining fresh independent
    inventory evidence, authenticating the protected session,
    proving source-side read-only permissions and consistent
    metadata observation, and retaining platform transaction locks.

    Successful reconciliation alone cannot establish history
    eligibility or authorize persistence.
    """

    try:
        _require(type(registration) is RegisteredDatabaseScope)
        _require(type(evidence) is DatabaseSessionScopeEvidence)
        _require(type(approved_identity) is ApprovedDatabaseIdentity)
        _require(type(approved_inventory) is ApprovedMetadataInventory)

        expected = approved_identity
        inventory = approved_inventory

        _require(type(expected.project_id) is UUID)
        _require(type(expected.data_source_id) is UUID)
        _require(expected.project_id == registration.project_id)
        _require(expected.data_source_id == registration.data_source_id)
        _require(expected.source_type == registration.source_type)

        _require(_positive(expected.connection_revision))
        _require(
            expected.connection_revision
            == registration.connection_revision
        )

        _require(_text(expected.principal))
        _require(_text(expected.server_identity))
        _require(_text(expected.database_identity))
        _require(_fingerprint(expected.trust_fingerprint))

        _require(expected.principal == evidence.principal)
        _require(expected.server_identity == evidence.server_identity)
        _require(expected.database_identity == evidence.database_identity)
        _require(expected.trust_fingerprint == registration.trust_fingerprint)

        _require(_text(expected.visibility_policy_id))
        _require(_positive(expected.visibility_policy_revision))

        _require(
            expected.visibility_policy_id
            == evidence.visibility_policy_id
        )
        _require(
            expected.visibility_policy_revision
            == evidence.visibility_policy_revision
        )

        _require(type(inventory.data_source_id) is UUID)
        _require(inventory.data_source_id == expected.data_source_id)

        _require(_positive(inventory.connection_revision))
        _require(
            inventory.connection_revision
            == expected.connection_revision
        )

        _require(
            inventory.visibility_policy_id
            == expected.visibility_policy_id
        )
        _require(_positive(inventory.visibility_policy_revision))
        _require(
            inventory.visibility_policy_revision
            == expected.visibility_policy_revision
        )
        _require(_positive(inventory.inventory_revision))

        _require(type(inventory.schemas) is tuple)
        _require(0 < len(inventory.schemas) <= MAX_OBJECTS)
        _require(all(_text(s) for s in inventory.schemas))
        _require(len(set(inventory.schemas)) == len(inventory.schemas))

        _require(type(observed_schemas) is tuple)
        _require(len(observed_schemas) <= MAX_OBJECTS)
        _require(all(_text(s) for s in observed_schemas))
        _require(len(set(observed_schemas)) == len(observed_schemas))

        schemas = frozenset(inventory.schemas)

        _require(frozenset(observed_schemas) == schemas)

        expected_map, expected_fields = _inventory_map(
            inventory.objects,
            schemas,
            expected.source_type,
        )

        observed_map, observed_fields = _inventory_map(
            observed_objects,
            schemas,
            expected.source_type,
        )

        _require(expected_map == observed_map)
        _require(expected_fields == observed_fields)

        scope = build_database_scope(
            registration,
            evidence,
        )

        return DatabaseVerificationResult(
            scope=scope,
            inventory_revision=inventory.inventory_revision,
            object_count=len(observed_map),
            field_count=observed_fields,
        )

    except TrustedDatabaseVerificationError:
        raise

    except Exception:
        raise TrustedDatabaseVerificationError(
            "Trusted database observation could not be verified."
        ) from None
