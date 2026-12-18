"""Regression coverage for SQL Server fixed-width object types."""

from unittest.mock import MagicMock, patch

import pytest

from app.services import protected_sqlserver_discovery as service


def test_catalog_query_trims_fixed_width_object_type():
    cursor = MagicMock()
    cursor.fetchmany.return_value = []

    assert service._discover_metadata(cursor) == ()

    query = cursor.execute.call_args.args[0]

    assert "RTRIM(o.type)" in query
    assert "WHERE o.type IN ('U', 'V')" in query


@pytest.mark.parametrize(
    ("object_type", "expected"),
    [
        ("U", "table"),
        ("V", "view"),
    ],
)
def test_normalized_object_types(object_type, expected):
    cursor = MagicMock()

    cursor.fetchmany.return_value = [
        ("dbo", "synthetic_object", object_type, 123)
    ]

    with patch.object(
        service,
        "_discover_fields",
        return_value=(),
    ):
        objects = service._discover_metadata(cursor)

    assert len(objects) == 1
    assert objects[0].object_type == expected


def test_unexpected_object_type_remains_rejected():
    cursor = MagicMock()

    cursor.fetchmany.return_value = [
        ("dbo", "synthetic_object", "P", 123)
    ]

    with pytest.raises(
        service.ProtectedSQLServerDiscoveryError
    ):
        service._discover_metadata(cursor)
