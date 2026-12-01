"""Structural contracts for trusted PostgreSQL TLS integration.

These tests do not connect to databases, execute migrations,
resolve source destinations, or access client credentials.
"""

from dataclasses import fields

import pytest

from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.models.data_quality_execution_connection_authorization import (
    DataQualityExecutionConnectionAuthorization,
)
from app.services.postgresql_execution_authorization import (
    PostgreSQLExecutionConnectionSnapshot,
)
from app.services.postgresql_profiling_connection_authorization import (
    PostgreSQLProfilingConnectionSnapshot,
)
from app.connectors.database.base import DatabaseConnectionConfig


@pytest.mark.parametrize(
    ("model", "column_name"),
    [
        (
            PostgreSQLConnectionIdentity,
            "verified_ca_sha256",
        ),
        (
            DataQualityExecutionConnectionAuthorization,
            "authorized_ca_sha256",
        ),
    ],
)
def test_tls_evidence_has_persistent_column(model, column_name):
    assert column_name in model.__table__.columns


@pytest.mark.parametrize(
    ("model", "column_name"),
    [
        (
            PostgreSQLConnectionIdentity,
            "verified_ca_sha256",
        ),
        (
            DataQualityExecutionConnectionAuthorization,
            "authorized_ca_sha256",
        ),
    ],
)
def test_tls_evidence_column_supports_legacy_records(
    model,
    column_name,
):
    column = model.__table__.columns.get(column_name)

    assert column is not None
    assert column.nullable is True
    assert column.type.length == 64
    assert column.default is None
    assert column.server_default is None


@pytest.mark.parametrize(
    "snapshot_type",
    [
        PostgreSQLExecutionConnectionSnapshot,
        PostgreSQLProfilingConnectionSnapshot,
    ],
)
def test_authorization_snapshot_carries_tls_binding(snapshot_type):
    snapshot_fields = {
        field.name: field
        for field in fields(snapshot_type)
    }

    assert "tls_binding" in snapshot_fields


@pytest.mark.parametrize(
    "snapshot_type",
    [
        PostgreSQLExecutionConnectionSnapshot,
        PostgreSQLProfilingConnectionSnapshot,
    ],
)
def test_authorization_snapshot_remains_immutable(snapshot_type):
    assert snapshot_type.__dataclass_params__.frozen is True


def test_shared_database_configuration_remains_connector_neutral():
    field_names = {
        field.name
        for field in fields(DatabaseConnectionConfig)
    }

    assert "tls_binding" not in field_names
    assert "verified_ca_sha256" not in field_names
    assert "authorized_ca_sha256" not in field_names
    assert "password" not in field_names
