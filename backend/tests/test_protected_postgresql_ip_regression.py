"""Regression coverage for protected PostgreSQL session IP formatting."""

import ast
import ipaddress
import inspect

import pytest

from app.services.protected_postgresql_discovery import (
    _read_session_identity,
)


def test_session_identity_sql_normalizes_inet_address():
    """Prevent reintroduction of the PostgreSQL inet text-cast defect."""

    source = inspect.getsource(_read_session_identity)
    tree = ast.parse(source)

    statements = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "inet_server_addr" in node.value
    ]

    assert len(statements) == 1

    statement = statements[0]

    assert (
        "pg_catalog.host(" in statement
    )

    assert (
        "inet_server_addr()::text" not in statement
    )


@pytest.mark.parametrize(
    "postgresql_value,expected",
    [
        ("10.20.30.40/32", "10.20.30.40"),
        ("172.19.0.2/32", "172.19.0.2"),
        ("192.168.10.15/32", "192.168.10.15"),
        ("2001:db8::10/128", "2001:db8::10"),
        ("fd00::5/128", "fd00::5"),
    ],
)
def test_postgresql_inet_text_requires_host_normalization(
    postgresql_value,
    expected,
):
    """Document the real driver formatting boundary for IPv4 and IPv6."""

    with pytest.raises(ValueError):
        ipaddress.ip_address(postgresql_value)

    normalized = str(
        ipaddress.ip_interface(postgresql_value).ip
    )

    assert normalized == expected

    assert ipaddress.ip_address(normalized) == (
        ipaddress.ip_address(expected)
    )
