from dataclasses import replace
from uuid import uuid4

import pytest

from app.connectors.base import (
    DiscoveredField,
    DiscoveredObject,
)
from app.services.database_scope_verification import (
    RegisteredDatabaseScope,
)
from app.services.protected_postgresql_discovery import (
    PostgreSQLDiscoveryObservation,
)
from app.services.protected_sqlserver_discovery import (
    SQLServerDiscoveryObservation,
    SQLServerSessionIdentity,
    SQLServerObservedObject,
    SQLServerObservedField,
)
from app.services.protected_metadata_adapter import (
    ProtectedMetadataAdapterError,
    normalize_protected_metadata,
)


@pytest.fixture(params=["postgresql", "sql_server"])
def observation(request):
    source_id = uuid4()

    if request.param == "postgresql":
        registration = RegisteredDatabaseScope(
            project_id=uuid4(),
            data_source_id=source_id,
            source_type="postgresql",
            connection_revision=1,
            host="synthetic.test",
            port=5432,
            database_name="synthetic",
            trust_fingerprint="a" * 64,
        )

        return PostgreSQLDiscoveryObservation(
            registration=registration,
            principal="reader",
            server_identity="12345",
            database_identity="678",
            server_ip="10.20.30.8",
            objects=(
                DiscoveredObject(
                    object_type="table",
                    object_name="customers",
                    native_name="approved.customers",
                    schema_name="approved",
                    fields=[
                        DiscoveredField(
                            field_name="id",
                            ordinal_position=1,
                            native_data_type="integer",
                            normalized_data_type="integer",
                            is_nullable=False,
                            is_primary_key=True,
                            is_unique=True,
                            default_value="synthetic-secret",
                            source_comment="synthetic-comment",
                        )
                    ],
                ),
            ),
        )

    return SQLServerDiscoveryObservation(
        approved_ip="10.20.30.8",
        data_source_id=source_id,
        connection_revision=1,
        trust_fingerprint="a" * 64,
        identity=SQLServerSessionIdentity(
            database_name="synthetic",
            principal="reader",
            original_login="reader",
            server_identity="synthetic-server",
            database_identity="5",
            server_ip="10.20.30.8",
            server_port=1433,
            session_id=52,
        ),
        objects=(
            SQLServerObservedObject(
                schema_name="approved",
                object_name="customers",
                object_type="table",
                native_object_id=123,
                fields=(
                    SQLServerObservedField(
                        field_name="id",
                        ordinal_position=1,
                        native_data_type="int",
                        max_length=None,
                        precision=10,
                        scale=0,
                        is_nullable=False,
                        is_primary_key=True,
                        is_unique=True,
                    ),
                ),
            ),
        ),
    )


def test_normalized_metadata(observation):
    result = normalize_protected_metadata(observation)

    assert result.field_count == 1
    assert len(result.objects) == 1
    assert result.history_eligible is False

    obj = result.objects[0].to_discovered_object()
    assert obj.schema_name == "approved"
    assert obj.object_name == "customers"
    assert obj.native_name == "approved.customers"
    assert obj.catalog_name is None
    assert obj.row_count is None

    item = obj.fields[0]
    assert item.normalized_data_type == "integer"
    assert item.is_primary_key is True
    assert item.is_unique is True
    assert item.is_nullable is False


def test_sensitive_metadata_not_transferred(observation):
    result = normalize_protected_metadata(observation)

    item = result.objects[0].fields[0]

    assert item.default_value is None
    assert item.source_comment is None


def test_inventory_matches_persistence_metadata(observation):
    result = normalize_protected_metadata(observation)

    obj = result.objects[0].to_discovered_object()
    inventory = result.inventory[0]

    assert inventory.schema == obj.schema_name
    assert inventory.name == obj.object_name
    assert inventory.object_type == obj.object_type

    assert [
        (f.name, f.ordinal)
        for f in inventory.fields
    ] == [
        (f.field_name, f.ordinal_position)
        for f in obj.fields
    ]


def test_persistence_objects_are_independent(observation):
    result = normalize_protected_metadata(observation)

    first = result.objects[0].to_discovered_object()
    first.fields.clear()

    second = result.objects[0].to_discovered_object()

    assert len(second.fields) == 1
    assert len(result.inventory[0].fields) == 1


def test_reject_duplicate_objects(observation):
    obj = observation.objects[0]

    with pytest.raises(ProtectedMetadataAdapterError):
        normalize_protected_metadata(
            replace(observation, objects=(obj, obj))
        )


@pytest.mark.parametrize("attribute,value", [
    ("schema_name", ""),
    ("schema_name", "approved.other"),
    ("object_name", "customers.other"),
    ("object_name", ""),
    ("object_type", "unsupported"),
])
def test_reject_invalid_object(observation, attribute, value):
    obj = replace(
        observation.objects[0],
        **{attribute: value},
    )

    with pytest.raises(ProtectedMetadataAdapterError):
        normalize_protected_metadata(
            replace(observation, objects=(obj,))
        )


def replace_fields(observation, fields):
    obj = observation.objects[0]

    if type(observation) is PostgreSQLDiscoveryObservation:
        fields = list(fields)
    else:
        fields = tuple(fields)

    return replace(
        observation,
        objects=(replace(obj, fields=fields),),
    )


def test_reject_duplicate_fields(observation):
    item = observation.objects[0].fields[0]

    with pytest.raises(ProtectedMetadataAdapterError):
        normalize_protected_metadata(
            replace_fields(observation, (item, item))
        )


def test_reject_empty_fields(observation):
    with pytest.raises(ProtectedMetadataAdapterError):
        normalize_protected_metadata(
            replace_fields(observation, ())
        )


@pytest.mark.parametrize("attribute,value", [
    ("field_name", ""),
    ("ordinal_position", 0),
    ("ordinal_position", True),
    ("native_data_type", ""),
    ("max_length", -1),
    ("max_length", True),
    ("is_nullable", None),
    ("is_primary_key", 1),
    ("is_unique", 1),
])
def test_reject_invalid_field(observation, attribute, value):
    item = replace(
        observation.objects[0].fields[0],
        **{attribute: value},
    )

    with pytest.raises(ProtectedMetadataAdapterError):
        normalize_protected_metadata(
            replace_fields(observation, (item,))
        )


def test_empty_observation_not_history_eligible(observation):
    result = normalize_protected_metadata(
        replace(observation, objects=())
    )

    assert result.field_count == 0
    assert result.inventory == ()
    assert result.history_eligible is False


def test_reject_unprotected_observation():
    with pytest.raises(ProtectedMetadataAdapterError):
        normalize_protected_metadata({})
