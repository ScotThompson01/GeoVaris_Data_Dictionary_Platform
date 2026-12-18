"""Offline tests for the protected SQL Server connection boundary."""

import hashlib
import socket
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from app.services import sqlserver_protected_connection as service


@pytest.fixture
def policy(tmp_path):
    return service.SQLServerDeploymentPolicy(
        enabled=True,
        allowed_destinations="sql-test:1433",
        allowed_ip_networks="10.20.30.0/24",
        certificate_path=tmp_path / "server.pem",
    )


def dns_result(address):
    return (
        socket.AF_INET,
        socket.SOCK_STREAM,
        socket.IPPROTO_TCP,
        "",
        (address, 1433),
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "sql_test:1433",
        "sql-test:0",
        "sql-test:65536",
        "sql-test:abc",
        "sql-test",
        "-sql:1433",
        "sql-:1433",
        "sql..test:1433",
        "sql-test:1433,",
        "sql-test:1433;Encrypt=no",
    ],
)
def test_invalid_destinations(value):
    with pytest.raises(
        service.SQLServerProtectedConnectionError
    ):
        service.parse_destinations(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "10.20.30.1",
        "10.20.30.1/24",
        "invalid/24",
        "10.20.30.0/33",
        "10.20.30.0/24,",
    ],
)
def test_invalid_networks(value):
    with pytest.raises(
        service.SQLServerProtectedConnectionError
    ):
        service.parse_networks(value)


def test_approved_destination(policy):
    with patch.object(
        service.socket,
        "getaddrinfo",
        return_value=[dns_result("10.20.30.8")],
    ):
        assert service.resolve_approved_sqlserver_ip(
            policy,
            "sql-test",
            1433,
        ) == "10.20.30.8"


def test_deterministic_address_selection(policy):
    with patch.object(
        service.socket,
        "getaddrinfo",
        return_value=[
            dns_result("10.20.30.9"),
            dns_result("10.20.30.2"),
        ],
    ):
        assert service.resolve_approved_sqlserver_ip(
            policy,
            "sql-test",
            1433,
        ) == "10.20.30.2"


@pytest.mark.parametrize(
    "addresses",
    [
        [],
        ["192.0.2.10"],
        ["10.20.30.8", "192.0.2.10"],
    ],
)
def test_dns_rejection(policy, addresses):
    with patch.object(
        service.socket,
        "getaddrinfo",
        return_value=[
            dns_result(address)
            for address in addresses
        ],
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            service.resolve_approved_sqlserver_ip(
                policy,
                "sql-test",
                1433,
            )


@pytest.mark.parametrize(
    "host,port",
    [
        ("wrong-host", 1433),
        ("sql-test", 1434),
        ("sql_test", 1433),
        ("sql-test", True),
    ],
)
def test_unapproved_destination_before_dns(
    policy,
    host,
    port,
):
    with patch.object(
        service.socket,
        "getaddrinfo",
    ) as resolve:

        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            service.resolve_approved_sqlserver_ip(
                policy,
                host,
                port,
            )

        resolve.assert_not_called()


def test_disabled_policy_before_dns(policy):
    with patch.object(
        service.socket,
        "getaddrinfo",
    ) as resolve:

        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            service.resolve_approved_sqlserver_ip(
                replace(policy, enabled=False),
                "sql-test",
                1433,
            )

        resolve.assert_not_called()


def test_strict_connection_string():
    value = service._connection_string(
        address="10.20.30.8",
        port=1433,
        database="synthetic",
        username="reader",
        password=SecretStr("synthetic-password"),
        certificate_path=Path("/private/server.pem"),
    )

    assert "SERVER={tcp:10.20.30.8,1433}" in value
    assert "Encrypt=Strict" in value
    assert "ServerCertificate={/private/server.pem}" in value
    assert "TrustServerCertificate" not in value
    assert "ApplicationIntent=ReadOnly" in value
    assert "ConnectRetryCount=0" in value


def test_odbc_value_escaping():
    assert service._odbc_value("a};b") == "{a}};b}"


def test_missing_certificate(policy):
    with pytest.raises(
        service.SQLServerProtectedConnectionError
    ):
        service.capture_sqlserver_tls_binding(policy)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not a certificate",
        b"x" * 65537,
    ],
)
def test_invalid_certificate(policy, content):
    policy.certificate_path.write_bytes(content)

    with pytest.raises(
        service.SQLServerProtectedConnectionError
    ):
        service.capture_sqlserver_tls_binding(policy)


def test_symlink_certificate_rejected(policy, tmp_path):
    target = tmp_path / "target.pem"
    target.write_bytes(b"synthetic")
    policy.certificate_path.symlink_to(target)

    with pytest.raises(
        service.SQLServerProtectedConnectionError
    ):
        service.capture_sqlserver_tls_binding(policy)


@pytest.fixture
def binding():
    content = b"synthetic-certificate"

    return service.SQLServerTLSBinding(
        sha256=hashlib.sha256(content).hexdigest(),
        certificate=content,
    )


@pytest.fixture
def arguments(policy, binding):
    return {
        "policy": policy,
        "host": "sql-test",
        "port": 1433,
        "database": "synthetic",
        "username": "reader",
        "password": SecretStr("synthetic-password"),
        "verified_trust_sha256": binding.sha256,
    }


def test_binding_repr_excludes_certificate(binding):
    assert "synthetic-certificate" not in repr(binding)


def test_connection_cleanup_and_revalidation(
    arguments,
    binding,
):
    connection = MagicMock()

    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ) as capture,
        patch.object(
            service,
            "resolve_approved_sqlserver_ip",
            return_value="10.20.30.8",
        ) as resolve,
        patch.object(
            service.pyodbc,
            "connect",
            return_value=connection,
        ) as connect,
        patch.object(service.pyodbc, "pooling", True),
    ):
        with service.open_protected_sqlserver_connection(
            **arguments
        ) as (opened, address):

            assert opened is connection
            assert address == "10.20.30.8"
            assert connection.timeout == 30
            assert service.pyodbc.pooling is False

        connect.assert_called_once()
        assert capture.call_count == 2
        assert resolve.call_count == 2

        connection.rollback.assert_called_once()
        connection.close.assert_called_once()


def test_fingerprint_mismatch_before_connect(
    arguments,
    binding,
):
    arguments["verified_trust_sha256"] = "0" * 64

    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ),
        patch.object(
            service.pyodbc,
            "connect",
        ) as connect,
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            with service.open_protected_sqlserver_connection(
                **arguments
            ):
                pass

        connect.assert_not_called()


@pytest.mark.parametrize(
    "key,value",
    [
        ("connect_timeout_seconds", 0),
        ("connect_timeout_seconds", 61),
        ("connect_timeout_seconds", True),
        ("query_timeout_seconds", 0),
        ("query_timeout_seconds", 301),
        ("verified_trust_sha256", "invalid"),
    ],
)
def test_invalid_connection_arguments(
    arguments,
    key,
    value,
):
    arguments[key] = value

    with patch.object(
        service.pyodbc,
        "connect",
    ) as connect:

        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            with service.open_protected_sqlserver_connection(
                **arguments
            ):
                pass

        connect.assert_not_called()


def test_sanitized_driver_error(arguments, binding):
    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ),
        patch.object(
            service,
            "resolve_approved_sqlserver_ip",
            return_value="10.20.30.8",
        ),
        patch.object(
            service.pyodbc,
            "connect",
            side_effect=RuntimeError(
                "synthetic-password"
            ),
        ),
        patch.object(service.pyodbc, "pooling", True),
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ) as error:
            with service.open_protected_sqlserver_connection(
                **arguments
            ):
                pass

        assert "synthetic-password" not in str(error.value)


def test_dns_change_rejected(arguments, binding):
    connection = MagicMock()

    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ),
        patch.object(
            service,
            "resolve_approved_sqlserver_ip",
            side_effect=[
                "10.20.30.8",
                "10.20.30.9",
            ],
        ),
        patch.object(
            service.pyodbc,
            "connect",
            return_value=connection,
        ),
        patch.object(service.pyodbc, "pooling", True),
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            with service.open_protected_sqlserver_connection(
                **arguments
            ):
                pass

        connection.rollback.assert_called_once()
        connection.close.assert_called_once()


def test_certificate_change_rejected(arguments, binding):
    connection = MagicMock()

    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            side_effect=[
                binding,
                replace(binding, sha256="0" * 64),
            ],
        ),
        patch.object(
            service,
            "resolve_approved_sqlserver_ip",
            return_value="10.20.30.8",
        ),
        patch.object(
            service.pyodbc,
            "connect",
            return_value=connection,
        ),
        patch.object(service.pyodbc, "pooling", True),
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            with service.open_protected_sqlserver_connection(
                **arguments
            ):
                pass

        connection.rollback.assert_called_once()
        connection.close.assert_called_once()


def test_body_failure_closes_connection(arguments, binding):
    connection = MagicMock()

    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ),
        patch.object(
            service,
            "resolve_approved_sqlserver_ip",
            return_value="10.20.30.8",
        ),
        patch.object(
            service.pyodbc,
            "connect",
            return_value=connection,
        ),
        patch.object(service.pyodbc, "pooling", True),
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            with service.open_protected_sqlserver_connection(
                **arguments
            ):
                raise RuntimeError("synthetic failure")

        connection.rollback.assert_called_once()
        connection.close.assert_called_once()
