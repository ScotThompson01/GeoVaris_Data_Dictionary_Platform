"""Offline SQL Server deployment approval regression."""

import inspect
import json
from hashlib import sha256
from uuid import UUID

import pytest

from app.services import database_discovery_approval as loader


SOURCE_ID = UUID(int=2)

SQL_PATH = "GEOVARIS_SQLSERVER_DISCOVERY_APPROVAL_PATH"
SQL_HASH = "GEOVARIS_SQLSERVER_DISCOVERY_APPROVAL_SHA256"


@pytest.fixture
def document():
    return {
        "format_version": 2,
        "identity": {
            "project_id": str(UUID(int=1)),
            "data_source_id": str(SOURCE_ID),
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
                        },
                    ],
                },
            ],
        },
    }


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in (
        SQL_PATH,
        SQL_HASH,
        loader.PATH_ENV,
        loader.HASH_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def provision(tmp_path, monkeypatch):
    def write(document, engine="sql_server", raw=None):
        if raw is None:
            raw = json.dumps(document).encode("utf-8")

        path = tmp_path / (engine + ".json")
        path.write_bytes(raw)

        digest = sha256(raw).hexdigest()

        if engine == "sql_server":
            monkeypatch.setenv(SQL_PATH, str(path))
            monkeypatch.setenv(SQL_HASH, digest)
        else:
            monkeypatch.setenv(loader.PATH_ENV, str(path))
            monkeypatch.setenv(loader.HASH_ENV, digest)

        return path, digest

    return write


def load():
    return loader.load_sqlserver_discovery_approval(
        data_source_id=SOURCE_ID,
    )


def reject():
    with pytest.raises(loader.DiscoveryApprovalError):
        load()


def test_valid_sqlserver_approval(document, provision):
    path, digest = provision(document)
    approval = load()

    assert approval.identity.source_type == "sql_server"
    assert approval.format_version == 2
    assert len(approval.technical_fields) == 1

    schema, name, technical = approval.technical_fields[0]

    assert (schema, name) == ("dbo", "customers")
    assert technical.name == "id"
    assert technical.ordinal == 1
    assert technical.native_data_type == "int"
    assert technical.numeric_precision == 10
    assert technical.numeric_scale == 0
    assert technical.max_length is None
    assert technical.is_nullable is False
    assert technical.is_primary_key is True
    assert technical.is_unique is True
    assert approval.identity.data_source_id == SOURCE_ID
    assert approval.identity.database_identity == "5"
    assert approval.manifest_sha256 == digest
    assert approval.inventory.inventory_revision == 1
    assert len(approval.inventory.objects) == 1


def test_empty_visible_schema_preserved(document, provision):
    provision(document)

    assert load().inventory.schemas == ("dbo", "empty_schema")


def test_sqlserver_view_supported(document, provision):
    document["inventory"]["objects"][0]["object_type"] = "view"
    provision(document)

    assert load().inventory.objects[0].object_type == "view"


def test_materialized_view_rejected(document, provision):
    document["inventory"]["objects"][0]["object_type"] = (
        "materialized_view"
    )
    provision(document)
    reject()


@pytest.mark.parametrize(
    "source_type",
    ["postgresql", "mysql", "sqlserver", "", None],
)
def test_wrong_engine_rejected(document, provision, source_type):
    document["identity"]["source_type"] = source_type
    provision(document)
    reject()


def test_missing_sqlserver_approval():
    reject()


def test_postgresql_configuration_cannot_authorize_sqlserver(
    document,
    provision,
):
    provision(document, engine="postgresql")
    reject()


def test_sqlserver_configuration_cannot_authorize_postgresql(
    document,
    provision,
):
    provision(document)

    with pytest.raises(loader.DiscoveryApprovalError):
        loader.load_database_discovery_approval(
            data_source_id=SOURCE_ID,
        )


def test_postgresql_rejects_sqlserver_manifest(document, provision):
    provision(document, engine="postgresql")

    with pytest.raises(loader.DiscoveryApprovalError):
        loader.load_database_discovery_approval(
            data_source_id=SOURCE_ID,
        )


def test_postgresql_compatibility(document, provision):
    document["identity"]["source_type"] = "postgresql"

    document["inventory"]["objects"][0]["object_type"] = (
        "materialized_view"
    )

    provision(document, engine="postgresql")

    result = loader.load_database_discovery_approval(
        data_source_id=SOURCE_ID,
    )

    assert result.identity.source_type == "postgresql"


def test_both_engines_independent(document, provision):
    provision(document)

    document["identity"]["source_type"] = "postgresql"
    document["identity"]["principal"] = "postgres_reader"

    provision(document, engine="postgresql")

    sql = load()

    pg = loader.load_database_discovery_approval(
        data_source_id=SOURCE_ID,
    )

    assert sql.identity.principal == "reader"
    assert pg.identity.principal == "postgres_reader"
    assert sql.manifest_sha256 != pg.manifest_sha256


def test_wrong_sqlserver_digest(document, provision, monkeypatch):
    provision(document)
    monkeypatch.setenv(SQL_HASH, "0" * 64)
    reject()


def test_modified_sqlserver_manifest(document, provision):
    path, digest = provision(document)
    path.write_bytes(path.read_bytes() + b" ")
    reject()


def test_wrong_sqlserver_source(document, provision):
    document["identity"]["data_source_id"] = str(UUID(int=3))
    provision(document)
    reject()


def test_unknown_credential_property(document, provision):
    document["identity"]["password"] = "synthetic-only"
    provision(document)
    reject()


def test_duplicate_json_key(document, provision):
    raw = json.dumps(document)
    assert raw.count('"format_version": 2') == 1
    raw = raw.replace(
        '"format_version": 2',
        '"format_version": 2, "format_version": 2',
        1,
    )
    assert raw.count('"format_version": 2') == 2
    provision(document, raw=raw.encode("utf-8"))
    reject()


@pytest.mark.parametrize(
    "key,value",
    [
        ("connection_revision", 0),
        ("connection_revision", True),
        ("visibility_policy_revision", -1),
        ("trust_fingerprint", "invalid"),
        ("principal", ""),
        ("database_identity", ""),
    ],
)
def test_invalid_identity(document, provision, key, value):
    document["identity"][key] = value
    provision(document)
    reject()


def test_duplicate_schema(document, provision):
    document["inventory"]["schemas"] = ["dbo", "dbo"]
    provision(document)
    reject()


def test_unapproved_schema(document, provision):
    document["inventory"]["objects"][0]["schema"] = "private"
    provision(document)
    reject()


def test_duplicate_field(document, provision):
    fields = document["inventory"]["objects"][0]["fields"]
    fields.append({"name": "id", "ordinal": 2})
    provision(document)
    reject()


def test_relative_manifest_path(document, provision, monkeypatch):
    provision(document)
    monkeypatch.setenv(SQL_PATH, "relative.json")
    reject()


def test_manifest_symlink_rejected(
    document,
    provision,
    monkeypatch,
    tmp_path,
):
    path, digest = provision(document)
    link = tmp_path / "linked.json"
    link.symlink_to(path)
    monkeypatch.setenv(SQL_PATH, str(link))
    reject()


def test_invalid_source_identifier_type(document, provision):
    provision(document)

    with pytest.raises(loader.DiscoveryApprovalError):
        loader.load_sqlserver_discovery_approval(
            data_source_id=str(SOURCE_ID),
        )


def test_public_entry_points_accept_only_source_identifier():
    for function in (
        loader.load_database_discovery_approval,
        loader.load_sqlserver_discovery_approval,
    ):
        parameters = inspect.signature(function).parameters

        assert list(parameters) == ["data_source_id"]
        assert parameters["data_source_id"].kind == (
            inspect.Parameter.KEYWORD_ONLY
        )


def test_unknown_internal_engine_rejected():
    with pytest.raises(loader.DiscoveryApprovalError):
        loader._load_approval(SOURCE_ID, "unknown")
