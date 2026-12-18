from dataclasses import replace
from uuid import uuid4

import pytest

from app.services.database_scope_verification import (
    RegisteredDatabaseScope,
    DatabaseSessionScopeEvidence,
)

from app.services.trusted_database_verification import (
    ApprovedDatabaseIdentity,
    ApprovedMetadataInventory,
    InventoryField,
    InventoryObject,
    TrustedDatabaseVerificationError,
    load_sqlserver_deployment_policy,
    verify_database_observation,
)


@pytest.fixture(params=["postgresql", "sql_server"])
def arguments(request):
    source_type = request.param
    project_id = uuid4()
    source_id = uuid4()

    registration = RegisteredDatabaseScope(
        project_id=project_id,
        data_source_id=source_id,
        source_type=source_type,
        connection_revision=2,
        host="synthetic.test",
        port=5432 if source_type == "postgresql" else 1433,
        database_name="synthetic",
        trust_fingerprint="a" * 64,
    )

    evidence = DatabaseSessionScopeEvidence(
        source_type=source_type,
        host=registration.host,
        port=registration.port,
        database_name=registration.database_name,
        principal="metadata_reader",
        server_identity="12345",
        database_identity="678",
        server_ip="10.20.30.8",
        approved_ip="10.20.30.8",
        trust_fingerprint=registration.trust_fingerprint,
        visibility_policy_id="approved-schemas",
        visibility_policy_revision=3,
        connection_revision=2,
        data_source_id=source_id,
    )

    identity = ApprovedDatabaseIdentity(
        project_id=project_id,
        data_source_id=source_id,
        source_type=source_type,
        connection_revision=2,
        principal="metadata_reader",
        server_identity="12345",
        database_identity="678",
        trust_fingerprint="a" * 64,
        visibility_policy_id="approved-schemas",
        visibility_policy_revision=3,
    )

    obj = InventoryObject(
        schema="approved",
        name="customers",
        object_type="table",
        fields=(
            InventoryField("id", 1),
            InventoryField("name", 2),
        ),
    )

    inventory = ApprovedMetadataInventory(
        data_source_id=source_id,
        connection_revision=2,
        visibility_policy_id="approved-schemas",
        visibility_policy_revision=3,
        inventory_revision=1,
        schemas=("approved",),
        objects=(obj,),
    )

    return dict(
        registration=registration,
        evidence=evidence,
        approved_identity=identity,
        approved_inventory=inventory,
        observed_schemas=("approved",),
        observed_objects=(obj,),
    )


def test_matching_evidence(arguments):
    result = verify_database_observation(**arguments)

    assert result.object_count == 1
    assert result.field_count == 2
    assert result.scope.scope_id.startswith("database:v1:")
    assert result.history_eligible is False


@pytest.mark.parametrize("attribute,value", [
    ("principal", "other_reader"),
    ("server_identity", "different_server"),
    ("database_identity", "different_database"),
    ("trust_fingerprint", "b" * 64),
    ("connection_revision", 3),
    ("connection_revision", True),
    ("visibility_policy_id", "other-policy"),
    ("visibility_policy_revision", 4),
    ("visibility_policy_revision", True),
])
def test_reject_identity_mismatch(arguments, attribute, value):
    arguments["approved_identity"] = replace(
        arguments["approved_identity"],
        **{attribute: value},
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


@pytest.mark.parametrize("attribute", [
    "project_id",
    "data_source_id",
])
def test_reject_identity_scope_mismatch(arguments, attribute):
    arguments["approved_identity"] = replace(
        arguments["approved_identity"],
        **{attribute: uuid4()},
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


@pytest.mark.parametrize("schemas", [
    (),
    ("other",),
    ("approved", "other"),
    ("approved", "approved"),
    ("approved", ""),
])
def test_reject_schema_mismatch(arguments, schemas):
    arguments["observed_schemas"] = schemas

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


def test_reject_missing_object(arguments):
    arguments["observed_objects"] = ()

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


def test_reject_duplicate_object(arguments):
    obj = arguments["observed_objects"][0]
    arguments["observed_objects"] = (obj, obj)

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


def test_reject_unexpected_object(arguments):
    obj = arguments["observed_objects"][0]

    arguments["observed_objects"] = (
        obj,
        replace(obj, name="unexpected"),
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


@pytest.mark.parametrize("fields", [
    (),
    (InventoryField("id", 1),),
    (InventoryField("id", 1), InventoryField("id", 2)),
    (InventoryField("id", 1), InventoryField("name", 1)),
    (InventoryField("id", 1), InventoryField("name", 3)),
    (InventoryField("id", 1), InventoryField("other", 2)),
    (InventoryField("id", 1), InventoryField("name", True)),
    (
        InventoryField("id", 1),
        InventoryField("name", 2),
        InventoryField("extra", 3),
    ),
])
def test_reject_field_mismatch(arguments, fields):
    obj = arguments["observed_objects"][0]

    arguments["observed_objects"] = (
        replace(obj, fields=fields),
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


def test_reject_object_type_change(arguments):
    obj = arguments["observed_objects"][0]

    arguments["observed_objects"] = (
        replace(obj, object_type="view"),
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


def test_reject_outside_approved_schema(arguments):
    obj = arguments["observed_objects"][0]

    arguments["observed_objects"] = (
        replace(obj, schema="restricted"),
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


@pytest.mark.parametrize("attribute,value", [
    ("connection_revision", 3),
    ("connection_revision", True),
    ("visibility_policy_revision", 4),
    ("visibility_policy_revision", True),
    ("visibility_policy_id", "other"),
    ("inventory_revision", 0),
    ("inventory_revision", True),
])
def test_reject_invalid_inventory_binding(
    arguments, attribute, value
):
    arguments["approved_inventory"] = replace(
        arguments["approved_inventory"],
        **{attribute: value},
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


def test_inventory_revision_does_not_change_scope(arguments):
    first = verify_database_observation(**arguments)

    arguments["approved_inventory"] = replace(
        arguments["approved_inventory"],
        inventory_revision=2,
    )

    second = verify_database_observation(**arguments)

    assert first.scope == second.scope
    assert second.inventory_revision == 2


def test_inventory_order_is_not_identity(arguments):
    obj = arguments["observed_objects"][0]

    arguments["observed_objects"] = (
        replace(obj, fields=tuple(reversed(obj.fields))),
    )

    assert verify_database_observation(
        **arguments
    ).field_count == 2


def test_approved_empty_schema_inventory(arguments):
    arguments["approved_inventory"] = replace(
        arguments["approved_inventory"],
        objects=(),
    )

    arguments["observed_objects"] = ()

    result = verify_database_observation(**arguments)

    assert result.object_count == 0
    assert result.history_eligible is False


def test_reject_unapproved_ip(arguments):
    arguments["evidence"] = replace(
        arguments["evidence"],
        server_ip="10.20.30.9",
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


def test_reject_evidence_revision_change(arguments):
    arguments["evidence"] = replace(
        arguments["evidence"],
        connection_revision=3,
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        verify_database_observation(**arguments)


ENVIRONMENT_KEYS = (
    "GEOVARIS_SQLSERVER_DISCOVERY_ENABLED",
    "GEOVARIS_SQLSERVER_ALLOWED_DESTINATIONS",
    "GEOVARIS_SQLSERVER_ALLOWED_IP_NETWORKS",
    "GEOVARIS_SQLSERVER_CERTIFICATE_PATH",
    "GEOVARIS_SQLSERVER_ENCRYPTION_MODE",
)


@pytest.fixture
def clean_environment(monkeypatch):
    for key in ENVIRONMENT_KEYS:
        monkeypatch.delenv(key, raising=False)

    return monkeypatch


def test_policy_disabled_by_default(clean_environment):
    policy = load_sqlserver_deployment_policy()

    assert policy.enabled is False
    assert policy.encryption_mode == "strict"


@pytest.mark.parametrize("value", ["yes", "1", "TRUE", ""])
def test_invalid_enable_flag(clean_environment, value):
    clean_environment.setenv(ENVIRONMENT_KEYS[0], value)

    with pytest.raises(TrustedDatabaseVerificationError):
        load_sqlserver_deployment_policy()


def test_enabled_policy_requires_configuration(clean_environment):
    clean_environment.setenv(ENVIRONMENT_KEYS[0], "true")

    with pytest.raises(TrustedDatabaseVerificationError):
        load_sqlserver_deployment_policy()


@pytest.fixture
def enabled_environment(clean_environment, tmp_path):
    certificate = tmp_path / "synthetic.pem"
    certificate.write_text("synthetic test placeholder")

    values = (
        "true",
        "synthetic.test:1433",
        "10.20.30.0/24",
        str(certificate),
        "strict",
    )

    for key, value in zip(ENVIRONMENT_KEYS, values):
        clean_environment.setenv(key, value)

    return clean_environment


@pytest.mark.parametrize("mode", ["strict", "mandatory"])
def test_explicit_tls_modes(enabled_environment, mode):
    enabled_environment.setenv(ENVIRONMENT_KEYS[4], mode)

    policy = load_sqlserver_deployment_policy()

    assert policy.enabled is True
    assert policy.encryption_mode == mode


@pytest.mark.parametrize("index,value", [
    (1, "*:1433"),
    (1, "synthetic.test:0"),
    (1, ""),
    (2, "invalid-network"),
    (2, ""),
    (3, "relative.pem"),
    (3, "/nonexistent/synthetic.pem"),
    (4, "optional"),
    (4, "disable"),
])
def test_reject_invalid_deployment_policy(
    enabled_environment, index, value
):
    enabled_environment.setenv(
        ENVIRONMENT_KEYS[index], value
    )

    with pytest.raises(TrustedDatabaseVerificationError):
        load_sqlserver_deployment_policy()
