from dataclasses import replace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.connectors.base import DiscoveredField, DiscoveredObject
from app.connectors.database.postgresql_connector import PostgreSQLConnector
from app.models.data_field import DataField
from app.models.data_source import DataSource
from app.models.source_object import SourceObject
from app.services.discovery_persistence import persist_discovered_object
from app.services import trusted_database_persistence as service
from app.services.database_scope_verification import RegisteredDatabaseScope
from app.services.protected_postgresql_discovery import PostgreSQLDiscoveryObservation
from app.services.protected_metadata_adapter import (
    normalize_protected_metadata,
    ProtectedMetadataAdapterError,
)
from app.services.trusted_database_verification import ApprovedDatabaseIdentity


@pytest.fixture
def setup():
    project, source = uuid4(), uuid4()

    registration = RegisteredDatabaseScope(
        project,
        source,
        "postgresql",
        1,
        "synthetic.test",
        5432,
        "synthetic",
        "a" * 64,
    )

    field = DiscoveredField(
        "amount",
        1,
        "numeric(8,-2)",
        "decimal",
        numeric_precision=8,
        numeric_scale=-2,
        is_nullable=True,
    )

    obj = DiscoveredObject(
        "table",
        "items",
        "approved.items",
        schema_name="approved",
        fields=[field],
    )

    obs = PostgreSQLDiscoveryObservation(
        registration,
        "reader",
        "123",
        "456",
        "10.20.30.8",
        (obj,),
    )

    approved = ApprovedDatabaseIdentity(
        project,
        source,
        "postgresql",
        1,
        "reader",
        "123",
        "456",
        "a" * 64,
        "synthetic-policy",
        1,
    )

    return obs, approved


@pytest.mark.parametrize(
    "scale",
    [-1000, -2, -1, 0, 2, 1000],
)
def test_numeric_scale_mapping(setup, scale):
    obs, _ = setup
    obj = obs.objects[0]

    field = replace(
        obj.fields[0],
        numeric_scale=scale,
    )

    result = normalize_protected_metadata(
        replace(
            obs,
            objects=(
                replace(obj, fields=[field]),
            ),
        )
    )

    assert result.objects[0].fields[0].numeric_scale == scale


@pytest.mark.parametrize(
    "scale",
    [-1001, 1001, True, "-2"],
)
def test_invalid_scale(setup, scale):
    obs, _ = setup
    obj = obs.objects[0]

    field = replace(
        obj.fields[0],
        numeric_scale=scale,
    )

    with pytest.raises(ProtectedMetadataAdapterError):
        normalize_protected_metadata(
            replace(
                obs,
                objects=(
                    replace(obj, fields=[field]),
                ),
            )
        )


def test_negative_scale_sql_and_mapping():
    cursor = MagicMock()

    cursor.fetchall.return_value = [
        (
            "amount",
            1,
            "numeric(8,-2)",
            None,
            8,
            -2,
            True,
            None,
            None,
            False,
            False,
        )
    ]

    fields = PostgreSQLConnector()._discover_fields(
        cursor,
        "approved",
        "items",
    )

    assert fields[0].numeric_scale == -2

    assert (
        "((a.atttypmod - 4) & 2047) # 1024"
        in cursor.execute.call_args.args[0]
    )


@pytest.mark.parametrize("preserve", [True, False])
def test_omission_policy(setup, preserve):
    obs, _ = setup

    source = DataSource(
        id=obs.registration.data_source_id
    )

    obj = SourceObject(
        id=uuid4(),
        row_count=12,
        description="business",
    )

    field = DataField(
        id=uuid4(),
        field_name="amount",
        default_value="old",
        source_comment="old comment",
    )

    db = MagicMock()

    db.scalar.return_value = obj
    db.scalars.return_value.all.return_value = [field]

    persist_discovered_object(
        db,
        source,
        obs.objects[0],
        preserve_omitted_metadata=preserve,
    )

    assert obj.row_count == (12 if preserve else None)

    assert field.default_value == (
        "old" if preserve else None
    )

    assert field.source_comment == (
        "old comment" if preserve else None
    )

    assert obj.description == "business"
    assert field.numeric_scale == -2

    db.add.assert_not_called()


@pytest.fixture
def staged(setup, monkeypatch):
    obs, approved = setup

    db = MagicMock()

    db.get_bind.return_value.dialect.name = "postgresql"
    db.in_transaction.return_value = False

    db.new = []
    db.dirty = []
    db.deleted = []

    source = DataSource(
        id=approved.data_source_id,
        project_id=approved.project_id,
    )

    db.scalar.side_effect = [
        source,
        object(),
        uuid4(),  # Final locked project management grant.
    ]

    db.scalars.return_value.all.return_value = []

    observe = MagicMock(return_value=obs)
    persist = MagicMock()
    auth = MagicMock()

    monkeypatch.setattr(
        service,
        "observe_protected_postgresql",
        observe,
    )

    monkeypatch.setattr(
        service,
        "build_postgresql_registered_scope",
        lambda *a: obs.registration,
    )

    monkeypatch.setattr(
        service,
        "persist_discovered_object",
        persist,
    )

    monkeypatch.setattr(
        service,
        "require_data_source_connection_manager",
        auth,
    )

    args = dict(
        user_id=uuid4(),
        data_source_id=approved.data_source_id,
        username="reader",
        password=SecretStr("synthetic"),
        approved_identity=approved,
    )

    return db, args, observe, persist, auth


def test_stage_success(staged):
    db, args, observe, persist, auth = staged

    scan = service.stage_trusted_postgresql_discovery(
        db,
        **args,
    )

    assert scan.status == "completed"

    assert scan.data_source_id == args["data_source_id"]

    assert (
        persist.call_args.kwargs["preserve_omitted_metadata"]
        is True
    )

    auth.assert_called_once()

    db.commit.assert_not_called()
    db.rollback.assert_not_called()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("project_id", uuid4()),
        ("connection_revision", 2),
        ("trust_fingerprint", "b" * 64),
        ("server_identity", "999"),
        ("database_identity", "999"),
    ],
)
def test_identity_mismatch(staged, attribute, value):
    db, args, observe, persist, auth = staged

    args["approved_identity"] = replace(
        args["approved_identity"],
        **{attribute: value},
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            db,
            **args,
        )

    persist.assert_not_called()
    db.rollback.assert_called_once()


def test_persistence_failure(staged):
    db, args, observe, persist, auth = staged

    persist.side_effect = RuntimeError("synthetic secret")

    with pytest.raises(
        service.TrustedDatabasePersistenceError
    ) as exc:
        service.stage_trusted_postgresql_discovery(
            db,
            **args,
        )

    assert "synthetic secret" not in str(exc.value)

    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_authorization_failure(staged):
    from fastapi import HTTPException

    db, args, observe, persist, auth = staged

    auth.side_effect = HTTPException(403)

    with pytest.raises(HTTPException):
        service.stage_trusted_postgresql_discovery(
            db,
            **args,
        )

    persist.assert_not_called()
    db.rollback.assert_called_once()


def test_dirty_session_rejected(staged):
    db, args, observe, persist, auth = staged

    db.dirty = [object()]

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            db,
            **args,
        )

    observe.assert_not_called()


def test_catalog_conflict(staged):
    db, args, observe, persist, auth = staged

    db.scalars.return_value.all.return_value = [object()]

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            db,
            **args,
        )

    persist.assert_not_called()
    db.rollback.assert_called_once()


@pytest.fixture
def inventory_staged(staged):
    from app.services.trusted_database_verification import (
        ApprovedMetadataInventory,
    )

    db, args, observe, persist, auth = staged

    observation = replace(
        observe.return_value,
        visible_schemas=("approved", "empty"),
    )

    observe.return_value = observation

    normalized = normalize_protected_metadata(observation)

    approved = args["approved_identity"]

    args["approved_inventory"] = ApprovedMetadataInventory(
        data_source_id=approved.data_source_id,
        connection_revision=approved.connection_revision,
        visibility_policy_id=approved.visibility_policy_id,
        visibility_policy_revision=approved.visibility_policy_revision,
        inventory_revision=1,
        schemas=("approved", "empty"),
        objects=normalized.inventory,
    )

    return db, args, observe, persist, auth


def test_verified_inventory_success(inventory_staged):
    db, args, observe, persist, auth = inventory_staged

    scan = service.stage_trusted_postgresql_discovery(
        db, **args
    )

    assert scan.status == "completed"

    assert scan.connector_version == (
        "protected-postgresql-verified-1.0"
    )

    assert observe.call_args.kwargs[
        "capture_visible_schemas"
    ] is True

    persist.assert_called_once()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "schemas",
    [
        None,
        (),
        ("approved",),
        ("approved", "empty", "restricted"),
        ("approved", "empty", "empty"),
    ],
)
def test_verified_schema_mismatch(
    inventory_staged, schemas
):
    db, args, observe, persist, auth = inventory_staged

    observe.return_value = replace(
        observe.return_value,
        visible_schemas=schemas,
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            db, **args
        )

    persist.assert_not_called()
    db.rollback.assert_called_once()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("connection_revision", 2),
        ("visibility_policy_revision", 2),
        ("visibility_policy_id", "different"),
        ("inventory_revision", 0),
        ("objects", ()),
    ],
)
def test_verified_inventory_mismatch(
    inventory_staged, attribute, value
):
    db, args, observe, persist, auth = inventory_staged

    args["approved_inventory"] = replace(
        args["approved_inventory"],
        **{attribute: value},
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            db, **args
        )

    persist.assert_not_called()
    db.rollback.assert_called_once()


# WP8 PostgreSQL version 2 technical approval integration.


@pytest.fixture
def wp8_approval(inventory_staged, tmp_path, monkeypatch):
    import json
    from hashlib import sha256

    from app.services import database_discovery_approval as loader

    db, args, observe, persist, auth = inventory_staged
    identity = args["approved_identity"]

    technical = {
        "name": "amount",
        "ordinal": 1,
        "native_data_type": "numeric(8,-2)",
        "max_length": None,
        "numeric_precision": 8,
        "numeric_scale": -2,
        "is_nullable": True,
        "is_primary_key": False,
        "is_unique": False,
    }

    document = {
        "format_version": 2,
        "identity": {
            "project_id": str(identity.project_id),
            "data_source_id": str(identity.data_source_id),
            "source_type": "postgresql",
            "connection_revision": 1,
            "principal": "reader",
            "server_identity": "123",
            "database_identity": "456",
            "trust_fingerprint": "a" * 64,
            "visibility_policy_id": "synthetic-policy",
            "visibility_policy_revision": 1,
        },
        "inventory": {
            "inventory_revision": 1,
            "schemas": ["approved", "empty"],
            "objects": [
                {
                    "schema": "approved",
                    "name": "items",
                    "object_type": "table",
                    "fields": [technical],
                }
            ],
        },
    }

    path = tmp_path / "postgresql-v2.json"

    def write():
        raw = json.dumps(document).encode("utf-8")
        path.write_bytes(raw)

        monkeypatch.setenv(loader.PATH_ENV, str(path))
        monkeypatch.setenv(
            loader.HASH_ENV,
            sha256(raw).hexdigest(),
        )

    def load():
        return loader.load_database_discovery_approval(
            data_source_id=identity.data_source_id,
        )

    def run():
        return service.stage_verified_postgresql_discovery(
            db,
            user_id=args["user_id"],
            data_source_id=identity.data_source_id,
            username=args["username"],
            password=args["password"],
        )

    write()

    return {
        "db": db,
        "args": args,
        "observe": observe,
        "persist": persist,
        "auth": auth,
        "document": document,
        "technical": technical,
        "write": write,
        "load": load,
        "run": run,
        "path": path,
        "loader": loader,
    }


def test_wp8_postgresql_v2_manifest(wp8_approval):
    ctx = wp8_approval
    approval = ctx["load"]()

    assert approval.format_version == 2
    assert approval.identity.source_type == "postgresql"
    assert len(approval.technical_fields) == 1

    schema, name, field = approval.technical_fields[0]

    assert schema == "approved"
    assert name == "items"
    assert field.name == "amount"
    assert field.ordinal == 1
    assert field.numeric_scale == -2
    assert field.numeric_precision == 8
    assert field.is_nullable is True
    assert field.is_primary_key is False
    assert field.is_unique is False


def test_wp8_postgresql_v2_staging(wp8_approval):
    ctx = wp8_approval

    result = ctx["run"]()

    assert result.status == "completed"
    ctx["persist"].assert_called_once()
    ctx["auth"].assert_called_once()

    assert (
        ctx["observe"].call_args.kwargs["capture_visible_schemas"]
        is True
    )

    ctx["db"].commit.assert_not_called()
    ctx["db"].rollback.assert_not_called()


def test_wp8_postgresql_v1_compatible(wp8_approval):
    ctx = wp8_approval
    ctx["document"]["format_version"] = 1

    field = ctx["technical"]

    for key in tuple(field):
        if key not in ("name", "ordinal"):
            del field[key]

    ctx["write"]()

    with pytest.raises(ctx["loader"].DiscoveryApprovalError):
        ctx["load"]()

    with pytest.raises(service.TrustedDatabasePersistenceError):
        ctx["run"]()

    ctx["observe"].assert_not_called()
    ctx["persist"].assert_not_called()
    ctx["db"].add.assert_not_called()
    ctx["db"].commit.assert_not_called()
    ctx["db"].rollback.assert_called_once()


def test_wp10_rejects_legacy_postgresql_approval(wp8_approval):
    ctx = wp8_approval

    legacy = replace(
        ctx["load"](),
        format_version=1,
        technical_fields=(),
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            ctx["db"],
            **ctx["args"],
            deployment_approval=legacy,
        )

    ctx["persist"].assert_not_called()
    ctx["db"].add.assert_not_called()
    ctx["db"].commit.assert_not_called()
    ctx["db"].rollback.assert_called_once()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("native_data_type", "numeric(9,-2)"),
        ("max_length", 100),
        ("numeric_precision", 9),
        ("numeric_scale", -3),
        ("is_nullable", False),
        ("is_primary_key", True),
        ("is_unique", True),
    ],
)
def test_wp8_technical_drift_before_writes(
    wp8_approval, attribute, value
):
    ctx = wp8_approval
    ctx["technical"][attribute] = value
    ctx["write"]()

    # Confirm that the manifest itself is valid.
    assert ctx["load"]().format_version == 2

    with pytest.raises(service.TrustedDatabasePersistenceError):
        ctx["run"]()

    ctx["observe"].assert_called_once()
    ctx["persist"].assert_not_called()
    ctx["db"].add.assert_not_called()
    ctx["db"].flush.assert_not_called()
    ctx["db"].commit.assert_not_called()
    assert ctx["db"].rollback.called


@pytest.mark.parametrize(
    "attribute",
    [
        "native_data_type",
        "max_length",
        "numeric_precision",
        "numeric_scale",
        "is_nullable",
        "is_primary_key",
        "is_unique",
    ],
)
def test_wp8_missing_technical_property(
    wp8_approval, attribute
):
    ctx = wp8_approval
    del ctx["technical"][attribute]
    ctx["write"]()

    with pytest.raises(ctx["loader"].DiscoveryApprovalError):
        ctx["load"]()

    ctx["persist"].assert_not_called()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("native_data_type", ""),
        ("native_data_type", None),
        ("max_length", -1),
        ("max_length", True),
        ("numeric_precision", -1),
        ("numeric_precision", False),
        ("numeric_scale", -1001),
        ("numeric_scale", 1001),
        ("numeric_scale", True),
        ("numeric_scale", "-2"),
        ("is_nullable", 1),
        ("is_primary_key", 0),
        ("is_unique", None),
    ],
)
def test_wp8_invalid_technical_property(
    wp8_approval, attribute, value
):
    ctx = wp8_approval
    ctx["technical"][attribute] = value
    ctx["write"]()

    with pytest.raises(ctx["loader"].DiscoveryApprovalError):
        ctx["load"]()


@pytest.mark.parametrize(
    "scale",
    [-1000, -2, -1, 0, 2, 1000],
)
def test_wp8_postgresql_numeric_scale_contract(
    wp8_approval, scale
):
    ctx = wp8_approval
    ctx["technical"]["numeric_scale"] = scale
    ctx["write"]()

    approval = ctx["load"]()

    assert approval.technical_fields[0][2].numeric_scale == scale


@pytest.mark.parametrize(
    "version",
    [0, 3, True, False, "2", None],
)
def test_wp8_invalid_manifest_version(
    wp8_approval, version
):
    ctx = wp8_approval
    ctx["document"]["format_version"] = version
    ctx["write"]()

    with pytest.raises(ctx["loader"].DiscoveryApprovalError):
        ctx["load"]()


def test_wp8_wrong_engine_rejected(wp8_approval):
    ctx = wp8_approval
    ctx["document"]["identity"]["source_type"] = "sql_server"
    ctx["write"]()

    with pytest.raises(ctx["loader"].DiscoveryApprovalError):
        ctx["load"]()


def test_wp8_unexpected_technical_key(wp8_approval):
    ctx = wp8_approval
    ctx["technical"]["unexpected"] = "synthetic"
    ctx["write"]()

    with pytest.raises(ctx["loader"].DiscoveryApprovalError):
        ctx["load"]()


def test_wp8_v1_rejects_technical_properties(wp8_approval):
    ctx = wp8_approval
    ctx["document"]["format_version"] = 1
    ctx["write"]()

    with pytest.raises(ctx["loader"].DiscoveryApprovalError):
        ctx["load"]()


def test_wp8_manifest_digest_rejection(wp8_approval):
    ctx = wp8_approval

    ctx["path"].write_bytes(
        ctx["path"].read_bytes() + b"\n"
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        ctx["run"]()

    ctx["observe"].assert_not_called()
    ctx["persist"].assert_not_called()
    ctx["db"].add.assert_not_called()
    ctx["db"].rollback.assert_called_once()


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "duplicate",
        "schema",
        "object",
        "field",
        "ordinal",
        "extra",
    ],
)
def test_wp8_technical_inventory_reconciliation(
    wp8_approval, mutation
):
    ctx = wp8_approval
    approval = ctx["load"]()

    schema, name, field = approval.technical_fields[0]

    entries = approval.technical_fields

    if mutation == "missing":
        entries = ()
    elif mutation == "duplicate":
        entries = entries + entries
    elif mutation == "schema":
        entries = (("other", name, field),)
    elif mutation == "object":
        entries = ((schema, "other", field),)
    elif mutation == "field":
        entries = (
            (schema, name, replace(field, name="other")),
        )
    elif mutation == "ordinal":
        entries = (
            (schema, name, replace(field, ordinal=2)),
        )
    elif mutation == "extra":
        entries = entries + (
            (schema, name, replace(field, name="extra")),
        )

    altered = replace(
        approval,
        technical_fields=entries,
    )

    normalized = normalize_protected_metadata(
        ctx["observe"].return_value
    )

    from app.services.technical_metadata_approval import (
        TechnicalMetadataApprovalError,
    )

    with pytest.raises(
        (
            service.TrustedDatabasePersistenceError,
            TechnicalMetadataApprovalError,
        )
    ):
        service._verify_technical_approval(
            altered,
            normalized,
        )


def test_wp8_deployment_identity_binding(wp8_approval):
    ctx = wp8_approval
    approval = ctx["load"]()

    altered = replace(
        approval,
        identity=replace(
            approval.identity,
            project_id=uuid4(),
        ),
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            ctx["db"],
            **ctx["args"],
            deployment_approval=altered,
        )

    ctx["observe"].assert_not_called()
    ctx["persist"].assert_not_called()
    ctx["db"].add.assert_not_called()
    assert ctx["db"].rollback.called


def test_wp8_deployment_inventory_binding(wp8_approval):
    ctx = wp8_approval
    approval = ctx["load"]()

    altered = replace(
        approval,
        inventory=replace(
            approval.inventory,
            inventory_revision=2,
        ),
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            ctx["db"],
            **ctx["args"],
            deployment_approval=altered,
        )

    ctx["observe"].assert_not_called()
    ctx["persist"].assert_not_called()
    ctx["db"].add.assert_not_called()
    assert ctx["db"].rollback.called


def test_wp8_approval_revalidation(
    wp8_approval, monkeypatch
):
    ctx = wp8_approval
    approval = ctx["load"]()

    changed = replace(
        approval,
        manifest_sha256="b" * 64,
    )

    reload_approval = MagicMock(
        side_effect=[approval, changed]
    )

    monkeypatch.setattr(
        service,
        "load_database_discovery_approval",
        reload_approval,
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        ctx["run"]()

    assert reload_approval.call_count == 2
    ctx["persist"].assert_called_once()
    ctx["db"].commit.assert_not_called()
    assert ctx["db"].rollback.called


def test_wp8_version_one_cannot_carry_technical_evidence(
    wp8_approval,
):
    ctx = wp8_approval
    approval = replace(
        ctx["load"](),
        format_version=1,
    )

    normalized = normalize_protected_metadata(
        ctx["observe"].return_value
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service._verify_technical_approval(
            approval,
            normalized,
        )


# WP9 PostgreSQL transaction-scoped authorization protection.


def test_wp9_shared_permission_lock_sql():
    from sqlalchemy.dialects import postgresql

    db = MagicMock()
    db.scalar.return_value = uuid4()

    user_id = uuid4()
    project_id = uuid4()

    service._lock_postgresql_management_grant(
        db,
        user_id=user_id,
        project_id=project_id,
    )

    db.scalar.assert_called_once()

    statement = db.scalar.call_args.args[0]

    compiled = statement.compile(
        dialect=postgresql.dialect()
    )

    sql = " ".join(str(compiled).lower().split())

    assert "project_access" in sql
    assert "for share" in sql
    assert "for key share" not in sql
    assert "skip locked" not in sql
    assert "nowait" not in sql
    assert "can_manage_data_source_connections is true" in sql

    assert user_id in compiled.params.values()
    assert project_id in compiled.params.values()

    assert statement.get_execution_options()["autoflush"] is False

    db.add.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_wp9_missing_management_grant():
    from fastapi import HTTPException

    db = MagicMock()
    db.scalar.return_value = None

    with pytest.raises(HTTPException) as error:
        service._lock_postgresql_management_grant(
            db,
            user_id=uuid4(),
            project_id=uuid4(),
        )

    assert error.value.status_code == 403

    db.add.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()


def test_wp9_present_management_grant():
    db = MagicMock()
    db.scalar.return_value = uuid4()

    result = service._lock_postgresql_management_grant(
        db,
        user_id=uuid4(),
        project_id=uuid4(),
    )

    assert result is None
    db.scalar.assert_called_once()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


@pytest.mark.parametrize(
    "fixture_name",
    ["staged", "inventory_staged"],
)
def test_wp9_revocation_before_staging(
    request, fixture_name
):
    from fastapi import HTTPException

    db, args, observe, persist, auth = (
        request.getfixturevalue(fixture_name)
    )

    approved = args["approved_identity"]

    source = DataSource(
        id=approved.data_source_id,
        project_id=approved.project_id,
    )

    db.scalar.side_effect = [source, object(), None]

    with pytest.raises(HTTPException) as error:
        service.stage_trusted_postgresql_discovery(
            db,
            **args,
        )

    assert error.value.status_code == 403
    assert db.scalar.call_count == 3

    observe.assert_called_once()
    auth.assert_called_once()
    persist.assert_not_called()

    db.add.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_called_once()


@pytest.mark.parametrize(
    "fixture_name",
    ["staged", "inventory_staged"],
)
def test_wp9_permission_lock_precedes_writes(
    request, fixture_name, monkeypatch
):
    db, args, observe, persist, auth = (
        request.getfixturevalue(fixture_name)
    )

    expected = args["approved_identity"]

    events = []

    original = service._lock_postgresql_management_grant

    def record_lock(session, *, user_id, project_id):
        assert session is db
        assert user_id == args["user_id"]
        assert project_id == expected.project_id

        original(
            session,
            user_id=user_id,
            project_id=project_id,
        )

        events.append("locked")

    def record_add(item):
        assert events == ["locked"]
        events.append("add")

    def record_flush():
        assert "locked" in events
        events.append("flush")

    def record_persist(*a, **kw):
        assert "locked" in events
        assert "add" in events
        events.append("persist")

    monkeypatch.setattr(
        service,
        "_lock_postgresql_management_grant",
        record_lock,
    )

    db.add.side_effect = record_add
    db.flush.side_effect = record_flush
    persist.side_effect = record_persist

    result = service.stage_trusted_postgresql_discovery(
        db,
        **args,
    )

    assert result.status == "completed"

    assert events[0] == "locked"
    assert events.count("locked") == 1
    assert events.index("locked") < events.index("add")
    assert events.index("locked") < events.index("persist")

    db.commit.assert_not_called()
    db.rollback.assert_not_called()


@pytest.mark.parametrize(
    "fixture_name",
    ["staged", "inventory_staged"],
)
def test_wp9_permission_lock_failure_rolls_back(
    request, fixture_name
):
    db, args, observe, persist, auth = (
        request.getfixturevalue(fixture_name)
    )

    approved = args["approved_identity"]

    source = DataSource(
        id=approved.data_source_id,
        project_id=approved.project_id,
    )

    db.scalar.side_effect = [
        source,
        object(),
        RuntimeError("Synthetic permission lock failure"),
    ]

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_trusted_postgresql_discovery(
            db,
            **args,
        )

    persist.assert_not_called()
    db.add.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_called_once()


def test_wp9_verified_v2_revocation(wp8_approval):
    from fastapi import HTTPException

    ctx = wp8_approval
    db = ctx["db"]
    approved = ctx["args"]["approved_identity"]

    source = DataSource(
        id=approved.data_source_id,
        project_id=approved.project_id,
    )

    db.scalar.side_effect = [source, object(), None]

    with pytest.raises(HTTPException) as error:
        ctx["run"]()

    assert error.value.status_code == 403

    ctx["observe"].assert_called_once()
    ctx["persist"].assert_not_called()

    db.add.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()
    assert db.rollback.called


def test_wp9_verified_v2_permission_lock(
    wp8_approval, monkeypatch
):
    ctx = wp8_approval

    original = service._lock_postgresql_management_grant

    tracker = MagicMock(wraps=original)

    monkeypatch.setattr(
        service,
        "_lock_postgresql_management_grant",
        tracker,
    )

    result = ctx["run"]()

    assert result.status == "completed"
    tracker.assert_called_once()

    assert tracker.call_args.args[0] is ctx["db"]

    assert tracker.call_args.kwargs["user_id"] == (
        ctx["args"]["user_id"]
    )

    assert tracker.call_args.kwargs["project_id"] == (
        ctx["args"]["approved_identity"].project_id
    )

    ctx["persist"].assert_called_once()

    ctx["db"].commit.assert_not_called()
    ctx["db"].rollback.assert_not_called()


def test_wp9_technical_rejection_before_permission_lock(
    wp8_approval, monkeypatch
):
    ctx = wp8_approval

    ctx["technical"]["numeric_scale"] = -3
    ctx["write"]()

    tracker = MagicMock()

    monkeypatch.setattr(
        service,
        "_lock_postgresql_management_grant",
        tracker,
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        ctx["run"]()

    tracker.assert_not_called()
    ctx["persist"].assert_not_called()

    ctx["db"].add.assert_not_called()
    ctx["db"].flush.assert_not_called()
    ctx["db"].commit.assert_not_called()

    assert ctx["db"].rollback.called


# WP11 controlled PostgreSQL historical snapshot integration.

def _wp11_pg_run(ctx, **options):
    args = ctx["args"]

    return service.stage_verified_postgresql_discovery(
        ctx["db"],
        user_id=args["user_id"],
        data_source_id=args["approved_identity"].data_source_id,
        username=args["username"],
        password=args["password"],
        **options,
    )


def test_wp11_pg_history_default_disabled(
    wp8_approval, monkeypatch
):
    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    scan = wp8_approval["run"]()

    assert scan.status == "completed"
    history.assert_not_called()
    wp8_approval["db"].commit.assert_not_called()


def test_wp11_pg_history_enabled(
    wp8_approval, monkeypatch
):
    from app.services.schema_snapshot_persistence import (
        build_schema_snapshot,
    )

    ctx = wp8_approval
    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    scan = _wp11_pg_run(ctx, record_history=True)

    history.assert_called_once()
    db, supplied_scan, objects = history.call_args.args
    scope = history.call_args.kwargs["verified_scope_id"]

    assert db is ctx["db"]
    assert supplied_scan is scan
    assert scan.status == "completed"
    assert scan.completed_at is not None
    assert scope.startswith("database:v1:")
    assert len(scope) == len("database:v1:") + 64
    assert len(objects) == 1

    snapshot = build_schema_snapshot(
        scan.data_source_id,
        scope,
        objects,
        completeness_verified=True,
    )

    assert snapshot.data_source_id == scan.data_source_id
    assert snapshot.scope_id == scope
    assert len(snapshot.objects) == 1
    assert snapshot.objects[0].fields[0].numeric_scale == -2
    assert snapshot.objects[0].fields[0].numeric_precision == 8

    ctx["db"].commit.assert_not_called()


def test_wp11_pg_snapshot_failure_rolls_back(
    wp8_approval, monkeypatch
):
    ctx = wp8_approval

    history = MagicMock(
        side_effect=RuntimeError("synthetic snapshot failure")
    )

    monkeypatch.setattr(service, "stage_discovery_history", history)

    with pytest.raises(service.TrustedDatabasePersistenceError) as caught:
        _wp11_pg_run(ctx, record_history=True)

    history.assert_called_once()
    assert "synthetic snapshot failure" not in str(caught.value)
    assert ctx["db"].rollback.called
    ctx["db"].commit.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [None, 0, 1, "true", "false", [], {}],
)
def test_wp11_pg_invalid_history_control(
    wp8_approval, monkeypatch, value
):
    ctx = wp8_approval
    history = MagicMock()

    monkeypatch.setattr(service, "stage_discovery_history", history)

    with pytest.raises(service.TrustedDatabasePersistenceError):
        _wp11_pg_run(ctx, record_history=value)

    history.assert_not_called()
    ctx["persist"].assert_not_called()
    ctx["db"].commit.assert_not_called()


def test_wp11_pg_draft_cannot_request_history():
    import inspect

    signature = inspect.signature(
        service.stage_trusted_postgresql_discovery
    )

    assert "record_history" not in signature.parameters
    assert "verified_scope_id" not in signature.parameters


def test_wp11_pg_no_caller_scope():
    import inspect

    signature = inspect.signature(
        service.stage_verified_postgresql_discovery
    )

    assert "verified_scope_id" not in signature.parameters
    assert "scope_id" not in signature.parameters
    assert signature.parameters["record_history"].default is False


def test_wp11_pg_unapproved_manifest_no_history(
    wp8_approval, monkeypatch
):
    ctx = wp8_approval

    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    ctx["path"].write_bytes(b"{}")

    with pytest.raises(service.TrustedDatabasePersistenceError):
        _wp11_pg_run(ctx, record_history=True)

    history.assert_not_called()
    ctx["persist"].assert_not_called()
    ctx["db"].commit.assert_not_called()


def test_wp11_pg_technical_drift_no_history(
    wp8_approval, monkeypatch
):
    ctx = wp8_approval
    history = MagicMock()

    monkeypatch.setattr(service, "stage_discovery_history", history)

    ctx["technical"]["numeric_scale"] = -1
    ctx["write"]()

    with pytest.raises(service.TrustedDatabasePersistenceError):
        _wp11_pg_run(ctx, record_history=True)

    history.assert_not_called()
    ctx["persist"].assert_not_called()
    ctx["db"].commit.assert_not_called()
