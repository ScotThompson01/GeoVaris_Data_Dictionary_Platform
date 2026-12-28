"""Offline trusted SQL Server persistence transaction regression."""

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

import app.db.base

from app.models.data_source import DataSource
from app.models.sqlserver_connection_identity import (
    SQLServerConnectionIdentity,
)

from app.services import trusted_sqlserver_persistence as service

from app.services.technical_metadata_approval import (
    ApprovedTechnicalField,
)
from app.services.database_discovery_approval import (
    DatabaseDiscoveryApproval,
)

from app.services.protected_sqlserver_discovery import (
    SQLServerDiscoveryObservation,
    SQLServerObservedField,
    SQLServerObservedObject,
    SQLServerSessionIdentity,
)

from app.services.sqlserver_protected_connection import (
    SQLServerDeploymentPolicy,
)

from app.services.trusted_database_verification import (
    ApprovedDatabaseIdentity,
    ApprovedMetadataInventory,
    InventoryField,
    InventoryObject,
)


ERROR = service.TrustedSQLServerPersistenceError


@pytest.fixture
def staged(monkeypatch):
    project_id = UUID(int=1)
    source_id = UUID(int=2)
    user_id = UUID(int=3)

    source = DataSource(
        id=source_id,
        project_id=project_id,
        source_type="sql_server",
        connection_mode="database",
        is_active=True,
    )

    registration = SQLServerConnectionIdentity(
        data_source_id=source_id,
        host="sql-test",
        port=1433,
        database_name="synthetic",
        connection_revision=1,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_trust_sha256="a" * 64,
    )

    identity = SQLServerSessionIdentity(
        database_name="synthetic",
        principal="reader",
        original_login="reader",
        server_identity="synthetic-server",
        database_identity="5",
        server_ip="10.20.30.8",
        server_port=1433,
        session_id=51,
    )

    observed_field = SQLServerObservedField(
        field_name="id",
        ordinal_position=1,
        native_data_type="int",
        max_length=None,
        precision=10,
        scale=0,
        is_nullable=False,
        is_primary_key=True,
        is_unique=True,
    )

    observed_object = SQLServerObservedObject(
        schema_name="dbo",
        object_name="customers",
        object_type="table",
        native_object_id=101,
        fields=(observed_field,),
    )

    observation = SQLServerDiscoveryObservation(
        data_source_id=source_id,
        connection_revision=1,
        trust_fingerprint="a" * 64,
        approved_ip="10.20.30.8",
        identity=identity,
        objects=(observed_object,),
        visible_schemas=("dbo", "empty_schema"),
    )

    approved_identity = ApprovedDatabaseIdentity(
        project_id=project_id,
        data_source_id=source_id,
        source_type="sql_server",
        connection_revision=1,
        principal="reader",
        server_identity="synthetic-server",
        database_identity="5",
        trust_fingerprint="a" * 64,
        visibility_policy_id="synthetic-policy",
        visibility_policy_revision=1,
    )

    inventory = ApprovedMetadataInventory(
        data_source_id=source_id,
        connection_revision=1,
        visibility_policy_id="synthetic-policy",
        visibility_policy_revision=1,
        inventory_revision=1,
        schemas=("dbo", "empty_schema"),
        objects=(
            InventoryObject(
                schema="dbo",
                name="customers",
                object_type="table",
                fields=(
                    InventoryField(
                        name="id",
                        ordinal=1,
                    ),
                ),
            ),
        ),
    )

    approval = DatabaseDiscoveryApproval(
        identity=approved_identity,
        inventory=inventory,
        manifest_sha256="b" * 64,
        format_version=2,
        technical_fields=(
            (
                "dbo",
                "customers",
                ApprovedTechnicalField(
                    name="id",
                    ordinal=1,
                    native_data_type="int",
                    max_length=None,
                    numeric_precision=10,
                    numeric_scale=0,
                    is_nullable=False,
                    is_primary_key=True,
                    is_unique=True,
                ),
            ),
        ),
    )

    policy = SQLServerDeploymentPolicy(
        enabled=True,
        allowed_destinations="sql-test:1433",
        allowed_ip_networks="10.20.30.0/24",
        certificate_path=Path("/private/synthetic.pem"),
        encryption_mode="strict",
    )

    db = MagicMock()

    db.get_bind.return_value.dialect.name = "postgresql"
    db.in_transaction.return_value = False
    db.new = []
    db.dirty = []
    db.deleted = []

    db.scalar.side_effect = [source, registration]
    db.scalars.return_value.all.return_value = []

    observe = MagicMock(return_value=observation)
    authorize = MagicMock()
    persist = MagicMock()
    load_approval = MagicMock(return_value=approval)
    load_policy = MagicMock(return_value=policy)

    monkeypatch.setattr(
        service,
        "observe_protected_sqlserver",
        observe,
    )

    monkeypatch.setattr(
        service,
        "require_data_source_connection_manager",
        authorize,
    )

    monkeypatch.setattr(
        service,
        "persist_discovered_object",
        persist,
    )

    monkeypatch.setattr(
        service,
        "load_sqlserver_discovery_approval",
        load_approval,
    )

    monkeypatch.setattr(
        service,
        "load_sqlserver_deployment_policy",
        load_policy,
    )

    return SimpleNamespace(
        db=db,
        source=source,
        registration=registration,
        observation=observation,
        approval=approval,
        policy=policy,
        observe=observe,
        authorize=authorize,
        persist=persist,
        load_approval=load_approval,
        load_policy=load_policy,
        arguments={
            "user_id": user_id,
            "data_source_id": source_id,
            "username": "reader",
            "password": SecretStr("synthetic-password"),
        },
    )


def run(context, **changes):
    return service.stage_verified_sqlserver_discovery(
        context.db,
        **{**context.arguments, **changes},
    )


def assert_rolled_back(context):
    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()
    context.db.delete.assert_not_called()


def test_successful_staging(staged):
    scan = run(staged)

    assert scan.status == "completed"
    assert scan.scan_type == "metadata"
    assert scan.data_source_id == staged.source.id
    assert scan.completed_at is not None
    assert scan.completed_at >= scan.started_at

    staged.db.begin_nested.assert_called_once()
    staged.db.add.assert_called_once_with(scan)
    staged.db.commit.assert_not_called()
    staged.db.rollback.assert_not_called()
    staged.db.delete.assert_not_called()

    staged.persist.assert_called_once()


def test_governance_preservation_requested(staged):
    run(staged)

    call = staged.persist.call_args

    assert call.kwargs["preserve_omitted_metadata"] is True

    discovered = call.args[2]

    assert discovered.object_name == "customers"
    assert discovered.schema_name == "dbo"
    assert discovered.catalog_name is None
    assert len(discovered.fields) == 1

    field = discovered.fields[0]

    assert field.field_name == "id"
    assert field.numeric_precision == 10
    assert field.numeric_scale == 0
    assert field.is_primary_key is True


def test_required_revalidation_counts(staged):
    run(staged)

    assert staged.authorize.call_count == 3
    assert staged.load_approval.call_count == 2
    assert staged.load_policy.call_count == 2

    staged.observe.assert_called_once()

    assert (
        staged.observe.call_args.kwargs["capture_visible_schemas"]
        is True
    )


def test_source_and_registration_rows_locked(staged):
    run(staged)

    assert staged.db.scalar.call_count == 2

    for call in staged.db.scalar.call_args_list:
        statement = call.args[0]
        assert "FOR UPDATE" in str(statement).upper()


def test_reject_non_postgresql_platform(staged):
    staged.db.get_bind.return_value.dialect.name = "sqlite"

    with pytest.raises(ERROR):
        run(staged)

    staged.db.begin_nested.assert_not_called()
    staged.observe.assert_not_called()


def test_reject_existing_transaction(staged):
    staged.db.in_transaction.return_value = True

    with pytest.raises(ERROR):
        run(staged)

    staged.db.begin_nested.assert_not_called()
    staged.db.rollback.assert_not_called()


@pytest.mark.parametrize("attribute", ["new", "dirty", "deleted"])
def test_reject_pending_changes(staged, attribute):
    setattr(staged.db, attribute, [object()])

    with pytest.raises(ERROR):
        run(staged)

    staged.db.begin_nested.assert_not_called()
    staged.db.rollback.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"user_id": "invalid"},
        {"data_source_id": "invalid"},
        {"username": ""},
        {"username": " reader"},
        {"password": SecretStr("")},
        {"password": "synthetic-password"},
    ],
)
def test_invalid_inputs_rejected(staged, changes):
    with pytest.raises(ERROR):
        run(staged, **changes)

    staged.observe.assert_not_called()
    staged.db.begin_nested.assert_not_called()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("is_active", False),
        ("source_type", "postgresql"),
        ("connection_mode", "file"),
    ],
)
def test_invalid_source_rolls_back(staged, attribute, value):
    setattr(staged.source, attribute, value)

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.observe.assert_not_called()


def test_missing_source_rolls_back(staged):
    staged.db.scalar.side_effect = [None]

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.observe.assert_not_called()


def test_unverified_registration_rolls_back(staged):
    staged.registration.is_verified = False

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.observe.assert_not_called()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("connection_revision", 2),
        ("principal", "other-reader"),
        ("project_id", UUID(int=99)),
        ("data_source_id", UUID(int=99)),
        ("source_type", "postgresql"),
        ("trust_fingerprint", "c" * 64),
    ],
)
def test_approval_identity_mismatch(staged, attribute, value):
    staged.load_approval.return_value = replace(
        staged.approval,
        identity=replace(
            staged.approval.identity,
            **{attribute: value},
        ),
    )

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.observe.assert_not_called()
    staged.persist.assert_not_called()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("enabled", False),
        ("encryption_mode", "mandatory"),
    ],
)
def test_deployment_policy_rejected(staged, attribute, value):
    staged.load_policy.return_value = replace(
        staged.policy,
        **{attribute: value},
    )

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.observe.assert_not_called()


@pytest.mark.parametrize(
    "schemas",
    [
        None,
        (),
        ("dbo",),
        ("dbo", "empty_schema", "unexpected"),
        ("dbo", "dbo"),
    ],
)
def test_invalid_schema_inventory(staged, schemas):
    staged.observe.return_value = replace(
        staged.observation,
        visible_schemas=schemas,
    )

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.persist.assert_not_called()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("approved_ip", "10.20.30.9"),
        ("connection_revision", 2),
        ("trust_fingerprint", "d" * 64),
        ("data_source_id", UUID(int=99)),
    ],
)
def test_observation_identity_mismatch(staged, attribute, value):
    staged.observe.return_value = replace(
        staged.observation,
        **{attribute: value},
    )

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.persist.assert_not_called()


def test_empty_observation_rejected(staged):
    staged.observe.return_value = replace(
        staged.observation,
        objects=(),
    )

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.persist.assert_not_called()


def test_unapproved_field_rejected(staged):
    inventory = staged.approval.inventory

    obj = replace(
        inventory.objects[0],
        fields=(InventoryField(name="other", ordinal=1),),
    )

    staged.load_approval.return_value = replace(
        staged.approval,
        inventory=replace(inventory, objects=(obj,)),
    )

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.persist.assert_not_called()


def test_catalog_conflict_rejected(staged):
    staged.db.scalars.return_value.all.return_value = [
        UUID(int=50)
    ]

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)
    staged.persist.assert_not_called()
    staged.db.add.assert_not_called()


@pytest.mark.parametrize("position", [1, 2, 3])
def test_authorization_rejection(staged, position):
    outcomes = [None] * 3
    outcomes[position - 1] = HTTPException(status_code=403)

    staged.authorize.side_effect = outcomes

    with pytest.raises(HTTPException) as caught:
        run(staged)

    assert caught.value.status_code == 403
    assert_rolled_back(staged)

    if position == 1:
        staged.observe.assert_not_called()

    if position < 3:
        staged.persist.assert_not_called()
    else:
        staged.persist.assert_called_once()


def test_changed_approval_rolls_back(staged):
    staged.load_approval.side_effect = [
        staged.approval,
        replace(staged.approval, manifest_sha256="c" * 64),
    ]

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_called_once()
    assert_rolled_back(staged)


def test_changed_policy_rolls_back(staged):
    staged.load_policy.side_effect = [
        staged.policy,
        replace(staged.policy, allowed_ip_networks="10.0.0.0/8"),
    ]

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_called_once()
    assert_rolled_back(staged)


def test_persistence_failure_sanitized(staged):
    staged.persist.side_effect = RuntimeError(
        "synthetic-password-private-source"
    )

    with pytest.raises(ERROR) as caught:
        run(staged)

    assert "synthetic-password" not in str(caught.value)
    assert "private-source" not in str(caught.value)
    assert caught.value.__suppress_context__ is True

    assert_rolled_back(staged)


def test_observation_failure_sanitized(staged):
    staged.observe.side_effect = RuntimeError(
        "synthetic-password-private-source"
    )

    with pytest.raises(ERROR) as caught:
        run(staged)

    assert "synthetic-password" not in str(caught.value)

    assert_rolled_back(staged)
    staged.persist.assert_not_called()


@pytest.mark.parametrize("position", [1, 2, 3])
def test_flush_failure_rolls_back(staged, position):
    outcomes = [None] * 3
    outcomes[position - 1] = RuntimeError(
        "synthetic flush failure"
    )

    staged.db.flush.side_effect = outcomes

    with pytest.raises(ERROR):
        run(staged)

    assert_rolled_back(staged)


def test_scan_does_not_commit_or_delete(staged):
    run(staged)

    staged.db.commit.assert_not_called()
    staged.db.delete.assert_not_called()

    assert staged.db.flush.call_count == 3


def _wp6_multiple_objects(staged):
    first = staged.observation.objects[0]

    second = replace(
        first,
        object_name="accounts",
        native_object_id=102,
    )

    observation = replace(
        staged.observation,
        objects=(first, second),
    )

    first_approved = staged.approval.inventory.objects[0]

    second_approved = replace(
        first_approved,
        name="accounts",
    )

    inventory = replace(
        staged.approval.inventory,
        objects=(first_approved, second_approved),
    )

    approval = replace(
        staged.approval,
        inventory=inventory,
        technical_fields=staged.approval.technical_fields + (
            (
                "dbo",
                "accounts",
                staged.approval.technical_fields[0][2],
            ),
        ),
    )

    staged.observe.return_value = observation
    staged.load_approval.return_value = approval

    return observation, approval


def test_wp6_extended_multiple_objects_success(staged):
    _wp6_multiple_objects(staged)

    result = run(staged)

    assert result.status == "completed"
    assert staged.persist.call_count == 2

    names = {
        item.args[2].object_name
        for item in staged.persist.call_args_list
    }

    assert names == {"customers", "accounts"}

    for item in staged.persist.call_args_list:
        assert item.kwargs["preserve_omitted_metadata"] is True

    staged.db.commit.assert_not_called()
    staged.db.rollback.assert_not_called()
    staged.db.delete.assert_not_called()


def test_wp6_extended_second_object_failure(staged):
    _wp6_multiple_objects(staged)

    staged.persist.side_effect = [
        None,
        RuntimeError("synthetic second object failure"),
    ]

    with pytest.raises(ERROR):
        run(staged)

    assert staged.persist.call_count == 2
    assert_rolled_back(staged)


def test_wp6_extended_later_catalog_conflict(staged):
    _wp6_multiple_objects(staged)

    first = MagicMock()
    first.all.return_value = []

    second = MagicMock()
    second.all.return_value = [UUID(int=99)]

    staged.db.scalars.side_effect = [first, second]

    with pytest.raises(ERROR):
        run(staged)

    assert staged.db.scalars.call_count == 2

    staged.persist.assert_not_called()
    staged.db.add.assert_not_called()

    assert_rolled_back(staged)


def test_wp6_extended_revocation_after_multiple_objects(staged):
    _wp6_multiple_objects(staged)

    staged.authorize.side_effect = [
        None,
        None,
        HTTPException(status_code=403),
    ]

    with pytest.raises(HTTPException) as caught:
        run(staged)

    assert caught.value.status_code == 403
    assert staged.persist.call_count == 2
    assert_rolled_back(staged)


def test_wp6_extended_approval_removed_after_staging(staged):
    staged.load_approval.side_effect = [
        staged.approval,
        RuntimeError("synthetic approval unavailable"),
    ]

    with pytest.raises(ERROR) as caught:
        run(staged)

    assert "synthetic approval" not in str(caught.value)
    staged.persist.assert_called_once()
    assert_rolled_back(staged)


def test_wp6_extended_policy_removed_after_staging(staged):
    staged.load_policy.side_effect = [
        staged.policy,
        RuntimeError("synthetic policy unavailable"),
    ]

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_called_once()
    assert_rolled_back(staged)


def test_wp6_extended_savepoint_release_failure(staged):
    nested = staged.db.begin_nested.return_value

    nested.__exit__.side_effect = RuntimeError(
        "synthetic release failure"
    )

    with pytest.raises(ERROR) as caught:
        run(staged)

    assert "synthetic release" not in str(caught.value)
    staged.persist.assert_called_once()
    assert_rolled_back(staged)


def test_wp6_extended_savepoint_creation_failure(staged):
    staged.db.begin_nested.side_effect = RuntimeError(
        "synthetic savepoint failure"
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.observe.assert_not_called()
    staged.persist.assert_not_called()
    assert_rolled_back(staged)


def test_wp6_extended_missing_registration(staged):
    staged.db.scalar.side_effect = [
        staged.source,
        None,
    ]

    with pytest.raises(ERROR):
        run(staged)

    staged.observe.assert_not_called()
    staged.persist.assert_not_called()
    assert_rolled_back(staged)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("server_identity", "unexpected-server"),
        ("database_identity", "999"),
        ("database_name", "unexpected-database"),
        ("original_login", "unexpected-login"),
        ("principal", "unexpected-principal"),
        ("server_port", 1444),
        ("server_ip", "10.20.30.99"),
        ("session_id", 0),
    ],
)
def test_wp6_extended_session_identity_rejected(
    staged,
    attribute,
    value,
):
    changed_identity = replace(
        staged.observation.identity,
        **{attribute: value},
    )

    staged.observe.return_value = replace(
        staged.observation,
        identity=changed_identity,
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_not_called()
    staged.db.add.assert_not_called()

    assert_rolled_back(staged)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("connection_revision", 2),
        ("inventory_revision", 0),
        ("visibility_policy_revision", 2),
        ("visibility_policy_id", "unexpected-policy"),
        ("data_source_id", UUID(int=99)),
    ],
)
def test_wp6_extended_inventory_identity_rejected(
    staged,
    attribute,
    value,
):
    changed_inventory = replace(
        staged.approval.inventory,
        **{attribute: value},
    )

    staged.load_approval.return_value = replace(
        staged.approval,
        inventory=changed_inventory,
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_not_called()
    staged.db.add.assert_not_called()

    assert_rolled_back(staged)


def test_wp6_extended_inventory_ordinal_mismatch(staged):
    original = staged.approval.inventory.objects[0]

    changed = replace(
        original,
        fields=(
            InventoryField(name="id", ordinal=2),
        ),
    )

    staged.load_approval.return_value = replace(
        staged.approval,
        inventory=replace(
            staged.approval.inventory,
            objects=(changed,),
        ),
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_not_called()
    assert_rolled_back(staged)


def test_wp6_extended_inventory_object_type_mismatch(staged):
    original = staged.approval.inventory.objects[0]

    changed = replace(original, object_type="view")

    staged.load_approval.return_value = replace(
        staged.approval,
        inventory=replace(
            staged.approval.inventory,
            objects=(changed,),
        ),
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_not_called()
    assert_rolled_back(staged)


def test_wp6_extended_registration_lookup_failure(staged):
    staged.db.scalar.side_effect = [
        staged.source,
        RuntimeError("synthetic registration lookup failure"),
    ]

    with pytest.raises(ERROR):
        run(staged)

    staged.observe.assert_not_called()
    staged.persist.assert_not_called()
    assert_rolled_back(staged)


def test_wp6_extended_catalog_lookup_failure(staged):
    staged.db.scalars.side_effect = RuntimeError(
        "synthetic catalog lookup failure"
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_not_called()
    staged.db.add.assert_not_called()

    assert_rolled_back(staged)


def test_wp6_extended_approval_unavailable_initially(staged):
    staged.load_approval.side_effect = RuntimeError(
        "synthetic approval unavailable"
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.observe.assert_not_called()
    staged.persist.assert_not_called()
    assert_rolled_back(staged)


def test_wp6_extended_policy_unavailable_initially(staged):
    staged.load_policy.side_effect = RuntimeError(
        "synthetic policy unavailable"
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.observe.assert_not_called()
    staged.persist.assert_not_called()
    assert_rolled_back(staged)


def test_wp6_extended_execution_order(staged):
    events = []

    def authorize(*args, **kwargs):
        events.append("authorize")

    def approval(*args, **kwargs):
        events.append("approval")
        return staged.approval

    def policy():
        events.append("policy")
        return staged.policy

    def observe(*args, **kwargs):
        events.append("observe")
        return staged.observation

    def persist(*args, **kwargs):
        events.append("persist")

    def flush():
        events.append("flush")

    staged.authorize.side_effect = authorize
    staged.load_approval.side_effect = approval
    staged.load_policy.side_effect = policy
    staged.observe.side_effect = observe
    staged.persist.side_effect = persist
    staged.db.flush.side_effect = flush

    result = run(staged)

    assert result.status == "completed"

    assert events == [
        "authorize",
        "approval",
        "policy",
        "observe",
        "authorize",
        "flush",
        "persist",
        "flush",
        "approval",
        "policy",
        "authorize",
        "flush",
    ]

    staged.db.commit.assert_not_called()
    staged.db.rollback.assert_not_called()


def test_wp6_extended_password_not_persisted_in_scan(staged):
    scan = run(staged)

    for value in vars(scan).values():
        if isinstance(value, str):
            assert "synthetic-password" not in value

    assert "synthetic-password" not in repr(scan)


def test_wp6_extended_approval_inventory_change_after_staging(staged):
    new_inventory = replace(
        staged.approval.inventory,
        inventory_revision=2,
    )

    staged.load_approval.side_effect = [
        staged.approval,
        replace(
            staged.approval,
            inventory=new_inventory,
        ),
    ]

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_called_once()
    assert_rolled_back(staged)

# WP7 technical approval manifest integration.


@pytest.fixture
def wp7_manifest(staged, monkeypatch, tmp_path):
    import json
    from hashlib import sha256
    from app.services import database_discovery_approval as loader

    document = {
        "format_version": 2,
        "identity": {
            "project_id": str(UUID(int=1)),
            "data_source_id": str(UUID(int=2)),
            "source_type": "sql_server",
            "connection_revision": 1,
            "principal": "reader",
            "server_identity": "synthetic-server",
            "database_identity": "5",
            "trust_fingerprint": "a" * 64,
            "visibility_policy_id": "synthetic-policy",
            "visibility_policy_revision": 1,
        },
        "inventory": {
            "inventory_revision": 1,
            "schemas": ["dbo", "empty_schema"],
            "objects": [
                {
                    "schema": "dbo",
                    "name": "customers",
                    "object_type": "table",
                    "fields": [
                        {
                            "name": "id",
                            "ordinal": 1,
                            "native_data_type": "int",
                            "max_length": None,
                            "numeric_precision": 10,
                            "numeric_scale": 0,
                            "is_nullable": False,
                            "is_primary_key": True,
                            "is_unique": True,
                        }
                    ],
                }
            ],
        },
    }

    path = tmp_path / "approval.json"

    def publish():
        raw = json.dumps(document).encode("utf-8")
        path.write_bytes(raw)

        monkeypatch.setenv(
            "GEOVARIS_SQLSERVER_DISCOVERY_APPROVAL_PATH",
            str(path),
        )

        monkeypatch.setenv(
            "GEOVARIS_SQLSERVER_DISCOVERY_APPROVAL_SHA256",
            sha256(raw).hexdigest(),
        )

    def load():
        return loader.load_sqlserver_discovery_approval(
            data_source_id=UUID(int=2),
        )

    monkeypatch.setattr(
        service,
        "load_sqlserver_discovery_approval",
        loader.load_sqlserver_discovery_approval,
    )

    publish()

    return SimpleNamespace(
        document=document,
        field=document["inventory"]["objects"][0]["fields"][0],
        publish=publish,
        load=load,
        loader=loader,
        path=path,
    )


def test_wp7_manifest_valid_v2(staged, wp7_manifest):
    approval = wp7_manifest.load()

    assert approval.format_version == 2
    assert len(approval.technical_fields) == 1

    schema, name, field = approval.technical_fields[0]

    assert schema == "dbo"
    assert name == "customers"
    assert field.name == "id"
    assert field.ordinal == 1
    assert field.native_data_type == "int"
    assert field.max_length is None
    assert field.numeric_precision == 10
    assert field.numeric_scale == 0
    assert field.is_nullable is False
    assert field.is_primary_key is True
    assert field.is_unique is True

    scan = run(staged)

    assert scan.status == "completed"
    staged.persist.assert_called_once()
    staged.db.rollback.assert_not_called()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("native_data_type", "bigint"),
        ("max_length", 100),
        ("numeric_precision", 18),
        ("numeric_scale", 2),
        ("is_nullable", True),
        ("is_primary_key", False),
        ("is_unique", False),
    ],
)
def test_wp7_manifest_drift_stops_persistence(
    staged, wp7_manifest, attribute, value
):
    wp7_manifest.field[attribute] = value
    wp7_manifest.publish()

    approval = wp7_manifest.load()
    assert approval.format_version == 2

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_not_called()
    staged.db.add.assert_not_called()
    assert_rolled_back(staged)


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
def test_wp7_manifest_missing_attribute_rejected(
    staged, wp7_manifest, attribute
):
    del wp7_manifest.field[attribute]
    wp7_manifest.publish()

    with pytest.raises(wp7_manifest.loader.DiscoveryApprovalError):
        wp7_manifest.load()

    with pytest.raises(ERROR):
        run(staged)

    staged.observe.assert_not_called()
    staged.persist.assert_not_called()
    assert_rolled_back(staged)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("native_data_type", ""),
        ("native_data_type", None),
        ("numeric_precision", True),
        ("numeric_precision", -1),
        ("numeric_scale", False),
        ("numeric_scale", -1),
        ("numeric_scale", 39),
        ("max_length", -1),
        ("max_length", True),
        ("is_nullable", 0),
        ("is_primary_key", 1),
        ("is_unique", "true"),
    ],
)
def test_wp7_manifest_invalid_attribute_rejected(
    wp7_manifest, attribute, value
):
    wp7_manifest.field[attribute] = value
    wp7_manifest.publish()

    with pytest.raises(wp7_manifest.loader.DiscoveryApprovalError):
        wp7_manifest.load()


@pytest.mark.parametrize("version", [0, 3, True, 2.0, "2", None])
def test_wp7_manifest_invalid_version(
    wp7_manifest, version
):
    wp7_manifest.document["format_version"] = version
    wp7_manifest.publish()

    with pytest.raises(wp7_manifest.loader.DiscoveryApprovalError):
        wp7_manifest.load()


def test_wp7_manifest_unapproved_property_rejected(wp7_manifest):
    wp7_manifest.field["unexpected_property"] = True
    wp7_manifest.publish()

    with pytest.raises(wp7_manifest.loader.DiscoveryApprovalError):
        wp7_manifest.load()


def test_wp7_manifest_v1_cannot_carry_v2_fields(wp7_manifest):
    wp7_manifest.document["format_version"] = 1
    wp7_manifest.publish()

    with pytest.raises(wp7_manifest.loader.DiscoveryApprovalError):
        wp7_manifest.load()


def test_wp7_manifest_v1_compatibility(staged, wp7_manifest):
    wp7_manifest.document["format_version"] = 1
    wp7_manifest.field.clear()
    wp7_manifest.field.update(name="id", ordinal=1)
    wp7_manifest.publish()

    with pytest.raises(wp7_manifest.loader.DiscoveryApprovalError):
        wp7_manifest.load()

    with pytest.raises(ERROR):
        run(staged)

    staged.observe.assert_not_called()
    staged.persist.assert_not_called()
    staged.db.add.assert_not_called()
    assert_rolled_back(staged)


def test_wp10_rejects_legacy_sqlserver_approval(staged):
    staged.load_approval.return_value = replace(
        staged.approval,
        format_version=1,
        technical_fields=(),
    )

    with pytest.raises(ERROR):
        run(staged)

    staged.db.add.assert_not_called()
    staged.persist.assert_not_called()
    assert_rolled_back(staged)


def test_wp7_manifest_digest_change_rejected(staged, wp7_manifest):
    wp7_manifest.path.write_bytes(b'{"format_version":2}')

    with pytest.raises(ERROR):
        run(staged)

    staged.observe.assert_not_called()
    staged.persist.assert_not_called()
    assert_rolled_back(staged)


def test_wp7_manifest_cross_engine_rejected(wp7_manifest):
    wp7_manifest.document["identity"]["source_type"] = "postgresql"
    wp7_manifest.publish()

    with pytest.raises(wp7_manifest.loader.DiscoveryApprovalError):
        wp7_manifest.load()


def test_wp7_manifest_changed_after_staging_rejected(
    staged, wp7_manifest
):
    def change_approval(*args, **kwargs):
        wp7_manifest.field["numeric_precision"] = 18
        wp7_manifest.publish()

    staged.persist.side_effect = change_approval

    with pytest.raises(ERROR):
        run(staged)

    staged.persist.assert_called_once()
    assert_rolled_back(staged)


def test_wp7_manifest_technical_evidence_not_in_repr(wp7_manifest):
    approval = wp7_manifest.load()

    assert "customers" not in repr(approval)
    assert "synthetic-server" not in repr(approval)
    assert "customer_balance" not in repr(approval)


# WP11 controlled SQL Server historical snapshot integration.

def test_wp11_sql_history_default_disabled(
    staged, monkeypatch
):
    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    scan = run(staged)

    assert scan.status == "completed"
    history.assert_not_called()
    staged.db.commit.assert_not_called()


def test_wp11_sql_history_enabled(
    staged, monkeypatch
):
    from app.services.schema_snapshot_persistence import (
        build_schema_snapshot,
    )

    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    scan = run(staged, record_history=True)

    history.assert_called_once()
    db, supplied_scan, objects = history.call_args.args
    scope = history.call_args.kwargs["verified_scope_id"]

    assert db is staged.db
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

    assert snapshot.scope_id == scope
    assert snapshot.data_source_id == scan.data_source_id
    assert len(snapshot.objects) == 1

    field = snapshot.objects[0].fields[0]
    assert field.field_name == "id"
    assert field.numeric_precision == 10
    assert field.numeric_scale == 0
    assert field.is_primary_key is True
    assert field.is_unique is True

    staged.db.commit.assert_not_called()


def test_wp11_sql_multiple_objects_one_snapshot(
    staged, monkeypatch
):
    _wp6_multiple_objects(staged)

    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    scan = run(staged, record_history=True)

    history.assert_called_once()
    objects = history.call_args.args[2]

    assert len(objects) == 2
    assert {obj.object_name for obj in objects} == {
        "customers", "accounts",
    }
    assert scan.status == "completed"

    staged.db.commit.assert_not_called()


def test_wp11_sql_snapshot_failure_rolls_back(
    staged, monkeypatch
):
    history = MagicMock(
        side_effect=RuntimeError("synthetic snapshot failure")
    )

    monkeypatch.setattr(service, "stage_discovery_history", history)

    with pytest.raises(ERROR) as caught:
        run(staged, record_history=True)

    history.assert_called_once()
    assert "synthetic snapshot failure" not in str(caught.value)
    assert_rolled_back(staged)


@pytest.mark.parametrize(
    "value",
    [None, 0, 1, "true", "false", [], {}],
)
def test_wp11_sql_invalid_history_control(
    staged, monkeypatch, value
):
    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    with pytest.raises(ERROR):
        run(staged, record_history=value)

    history.assert_not_called()
    staged.persist.assert_not_called()
    staged.db.commit.assert_not_called()


def test_wp11_sql_no_caller_scope():
    import inspect

    signature = inspect.signature(
        service.stage_verified_sqlserver_discovery
    )

    assert "verified_scope_id" not in signature.parameters
    assert "scope_id" not in signature.parameters
    assert signature.parameters["record_history"].default is False


def test_wp11_sql_approval_change_no_history(
    staged, monkeypatch
):
    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    staged.load_approval.side_effect = [
        staged.approval,
        replace(staged.approval, manifest_sha256="e" * 64),
    ]

    with pytest.raises(ERROR):
        run(staged, record_history=True)

    history.assert_not_called()
    assert_rolled_back(staged)


def test_wp11_sql_policy_change_no_history(
    staged, monkeypatch
):
    history = MagicMock()
    monkeypatch.setattr(service, "stage_discovery_history", history)

    staged.load_policy.side_effect = [
        staged.policy,
        replace(staged.policy, enabled=False),
    ]

    with pytest.raises(ERROR):
        run(staged, record_history=True)

    history.assert_not_called()
    assert_rolled_back(staged)
