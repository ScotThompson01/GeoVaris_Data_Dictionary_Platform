"""Regression coverage for PostgreSQL key metadata SQL.

These tests validate query construction and connector mapping.
Live catalog semantics require disposable PostgreSQL integration.
"""

import ast
import inspect
import textwrap
from unittest.mock import Mock

import pytest

from app.connectors.database.postgresql_connector import (
    PostgreSQLConnector,
)


def metadata_sql():
    source = textwrap.dedent(
        inspect.getsource(
            PostgreSQLConnector._discover_fields
        )
    )

    tree = ast.parse(source)

    statements = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "pg_catalog.pg_attribute" in node.value
    ]

    assert len(statements) == 1
    return " ".join(statements[0].split())


def key_predicates():
    sql = metadata_sql()

    primary = sql.split(
        "AND i.indisprimary", 1
    )[1].split(
        "AS is_primary_key", 1
    )[0]

    unique = sql.split(
        "AND i.indisunique", 1
    )[1].split(
        "AS is_unique", 1
    )[0]

    return primary, unique


@pytest.mark.parametrize("condition", [
    "i.indisvalid",
    "i.indisready",
    "i.indislive",
    "WITH ORDINALITY",
    "k.position <= i.indnkeyatts",
    "k.attnum = a.attnum",
])
def test_primary_key_membership(condition):
    primary, _ = key_predicates()

    assert condition in primary


@pytest.mark.parametrize("condition", [
    "i.indisvalid",
    "i.indisready",
    "i.indislive",
    "i.indpred IS NULL",
    "i.indexprs IS NULL",
    "i.indnkeyatts = 1",
    "i.indkey[0] = a.attnum",
])
def test_single_field_unique_predicate(condition):
    _, unique = key_predicates()

    assert condition in unique


def test_composite_primary_key_membership_preserved():
    primary, _ = key_predicates()

    assert "i.indnkeyatts = 1" not in primary


def test_legacy_any_predicate_removed():
    assert "a.attnum = ANY(i.indkey)" not in metadata_sql()


@pytest.mark.parametrize("primary,unique", [
    (True, True),
    (True, False),
    (False, True),
    (False, False),
])
def test_key_metadata_mapping(primary, unique):
    cursor = Mock()

    cursor.fetchall.return_value = [
        (
            "synthetic_id",
            1,
            "integer",
            None,
            None,
            None,
            False,
            None,
            None,
            primary,
            unique,
        )
    ]

    fields = PostgreSQLConnector()._discover_fields(
        cursor=cursor,
        schema_name="synthetic",
        object_name="example",
    )

    assert len(fields) == 1
    assert fields[0].is_primary_key is primary
    assert fields[0].is_unique is unique
    assert fields[0].normalized_data_type == "integer"

    assert cursor.execute.call_args.args[1] == (
        "synthetic",
        "example",
    )
