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
