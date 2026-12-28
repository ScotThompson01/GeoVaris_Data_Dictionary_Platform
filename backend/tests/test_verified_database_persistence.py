from dataclasses import replace
from hashlib import sha256
from unittest.mock import MagicMock
from uuid import uuid4
import json

import pytest
from pydantic import SecretStr

from app.services import database_discovery_approval as loader
from app.services import trusted_database_persistence as service
from app.services.protected_postgresql_discovery import (
    _discover_visible_schemas,
    ProtectedDiscoveryError,
)


@pytest.fixture
def manifest(tmp_path, monkeypatch):
    source = uuid4()

    document = {
        "format_version": 2,
        "identity": {
            "project_id": str(uuid4()),
            "data_source_id": str(source),
            "source_type": "postgresql",
            "connection_revision": 1,
            "principal": "synthetic_reader",
            "server_identity": "123456",
            "database_identity": "12345",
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
                    "fields": [
                        {
                            "name": "id",
                            "ordinal": 1,
                            "native_data_type": "integer",
                            "max_length": None,
                            "numeric_precision": 10,
                            "numeric_scale": 0,
                            "is_nullable": False,
                            "is_primary_key": True,
                            "is_unique": True,
                        },
                    ],
                }
            ],
        },
    }

    path = tmp_path / "approval.json"

    def write(raw=None):
        if raw is None:
            raw = json.dumps(document).encode("utf-8")

        path.write_bytes(raw)

        monkeypatch.setenv(
            loader.PATH_ENV,
            str(path),
        )

        monkeypatch.setenv(
            loader.HASH_ENV,
            sha256(raw).hexdigest(),
        )

    write()

    return source, document, path, write


def load(source):
    return loader.load_database_discovery_approval(
        data_source_id=source,
    )


def test_valid_manifest(manifest):
    source, document, path, write = manifest

    approval = load(source)

    assert approval.identity.data_source_id == source
    assert approval.inventory.schemas == ("approved", "empty")
    assert approval.format_version == 2
    assert len(approval.technical_fields) == 1

    schema, name, technical = approval.technical_fields[0]

    assert (schema, name) == ("approved", "items")
    assert technical.name == "id"
    assert technical.ordinal == 1
    assert technical.native_data_type == "integer"
    assert technical.numeric_precision == 10
    assert technical.numeric_scale == 0
    assert technical.max_length is None
    assert technical.is_nullable is False
    assert technical.is_primary_key is True
    assert technical.is_unique is True
    assert approval.inventory.objects[0].fields[0].name == "id"
    assert approval.manifest_sha256 == sha256(
        path.read_bytes()
    ).hexdigest()


@pytest.mark.parametrize(
    "variable",
    [loader.PATH_ENV, loader.HASH_ENV],
)
def test_missing_deployment_configuration(
    manifest, monkeypatch, variable
):
    source, _, _, _ = manifest

    monkeypatch.delenv(variable)

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_wrong_digest(manifest, monkeypatch):
    source, _, _, _ = manifest

    monkeypatch.setenv(loader.HASH_ENV, "b" * 64)

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_manifest_modified_after_approval(manifest):
    source, _, path, _ = manifest

    path.write_bytes(path.read_bytes() + b" ")

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_wrong_source(manifest):
    with pytest.raises(loader.DiscoveryApprovalError):
        load(uuid4())


def test_relative_path(manifest, monkeypatch):
    source, _, _, _ = manifest

    monkeypatch.setenv(loader.PATH_ENV, "approval.json")

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_symbolic_link_rejected(
    manifest, tmp_path, monkeypatch
):
    source, _, path, _ = manifest

    link = tmp_path / "alias.json"
    link.symlink_to(path)

    monkeypatch.setenv(loader.PATH_ENV, str(link))

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_hard_link_rejected(manifest, tmp_path):
    source, _, path, _ = manifest

    link = tmp_path / "alias.json"
    link.hardlink_to(path)

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_duplicate_json_key(manifest):
    source, document, _, write = manifest

    raw = json.dumps(document)
    assert raw.count('"format_version": 2') == 1
    raw = raw.replace(
        '"format_version": 2',
        '"format_version": 2, "format_version": 2',
        1,
    )
    assert raw.count('"format_version": 2') == 2
    write(raw.encode("utf-8"))

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("identity", "connection_revision", 0),
        ("identity", "connection_revision", True),
        ("identity", "source_type", "sql_server"),
        ("identity", "principal", ""),
        ("identity", "trust_fingerprint", "invalid"),
        ("identity", "visibility_policy_revision", 0),
        ("inventory", "inventory_revision", 0),
        ("inventory", "schemas", ["approved", "approved"]),
        ("inventory", "schemas", []),
        ("inventory", "objects", []),
    ],
)
def test_invalid_manifest_values(
    manifest, section, key, value
):
    source, document, _, write = manifest

    document[section][key] = value
    write()

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_unexpected_credential_property(manifest):
    source, document, _, write = manifest

    document["identity"]["password"] = "synthetic"
    write()

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_object_outside_approved_schema(manifest):
    source, document, _, write = manifest

    document["inventory"]["objects"][0]["schema"] = "restricted"
    write()

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_duplicate_field(manifest):
    source, document, _, write = manifest

    fields = document["inventory"]["objects"][0]["fields"]

    fields.append(dict(fields[0]))

    write()

    with pytest.raises(loader.DiscoveryApprovalError):
        load(source)


def test_visible_schemas_includes_empty_schema():
    cursor = MagicMock()

    cursor.fetchall.return_value = [
        ("approved",),
        ("empty",),
    ]

    assert _discover_visible_schemas(cursor) == (
        "approved", "empty"
    )

    query = cursor.execute.call_args.args[0]

    assert "pg_catalog.pg_namespace" in query
    assert "has_schema_privilege" in query
    assert "LIMIT 10001" in query


def test_visible_schema_limit():
    cursor = MagicMock()

    cursor.fetchall.return_value = [
        (f"schema_{i}",)
        for i in range(10001)
    ]

    with pytest.raises(ProtectedDiscoveryError):
        _discover_visible_schemas(cursor)


def test_duplicate_visible_schema():
    cursor = MagicMock()

    cursor.fetchall.return_value = [
        ("approved",),
        ("approved",),
    ]

    with pytest.raises(ProtectedDiscoveryError):
        _discover_visible_schemas(cursor)


@pytest.fixture
def staged(manifest, monkeypatch):
    source, _, _, _ = manifest

    approval = load(source)

    db = MagicMock()

    db.in_transaction.return_value = False
    db.new = []
    db.dirty = []
    db.deleted = []

    stage = MagicMock()

    monkeypatch.setattr(
        service,
        "stage_trusted_postgresql_discovery",
        stage,
    )

    args = {
        "user_id": uuid4(),
        "data_source_id": source,
        "username": "synthetic_reader",
        "password": SecretStr("synthetic"),
    }

    return db, args, stage, approval


def test_verified_entry_point(staged):
    db, args, stage, approval = staged

    result = service.stage_verified_postgresql_discovery(
        db, **args
    )

    assert result is stage.return_value

    assert stage.call_args.kwargs["approved_identity"] == (
        approval.identity
    )

    assert stage.call_args.kwargs["approved_inventory"] == (
        approval.inventory
    )

    db.commit.assert_not_called()


def test_verified_entry_rejects_missing_approval(
    staged, monkeypatch
):
    db, args, stage, _ = staged

    monkeypatch.delenv(loader.PATH_ENV)

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_verified_postgresql_discovery(
            db, **args
        )

    stage.assert_not_called()
    db.rollback.assert_called_once()


def test_approval_change_during_staging(
    staged, monkeypatch
):
    db, args, stage, approval = staged

    monkeypatch.setattr(
        service,
        "load_database_discovery_approval",
        MagicMock(
            side_effect=[
                approval,
                replace(
                    approval,
                    manifest_sha256="b" * 64,
                ),
            ]
        ),
    )

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_verified_postgresql_discovery(
            db, **args
        )

    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_dirty_session_rejected(staged):
    db, args, stage, _ = staged

    db.dirty = [object()]

    with pytest.raises(service.TrustedDatabasePersistenceError):
        service.stage_verified_postgresql_discovery(
            db, **args
        )

    stage.assert_not_called()
    db.rollback.assert_not_called()
