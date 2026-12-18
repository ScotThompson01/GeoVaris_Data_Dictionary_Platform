"""Offline validation of explicit SQL Server TLS modes."""

import hashlib
import ssl

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from app.services import sqlserver_protected_connection as service


@pytest.fixture
def policy():
    return service.SQLServerDeploymentPolicy(
        enabled=True,
        allowed_destinations="sql-test:1433",
        allowed_ip_networks="10.20.30.0/24",
        certificate_path=Path("/private/ca.pem"),
    )


@pytest.fixture
def binding():
    content = b"synthetic-ca"

    return service.SQLServerTLSBinding(
        sha256=hashlib.sha256(
            b"geovaris-sqlserver-mandatory-v1\x00"
            + content
        ).hexdigest(),
        certificate=content,
    )


@pytest.fixture
def arguments(policy, binding):
    return {
        "policy": replace(
            policy,
            encryption_mode="mandatory",
        ),
        "host": "sql-test",
        "port": 1433,
        "database": "synthetic",
        "username": "reader",
        "password": SecretStr("synthetic-password"),
        "verified_trust_sha256": binding.sha256,
    }


def connection_string(**changes):
    arguments = {
        "address": "10.20.30.8",
        "port": 1433,
        "database": "synthetic",
        "username": "reader",
        "password": SecretStr("synthetic-password"),
        "certificate_path": Path("/private/cert.pem"),
    }

    arguments.update(changes)

    return service._connection_string(
        **arguments
    )


def test_default_policy_remains_strict(policy):
    assert policy.encryption_mode == "strict"


def test_default_connection_remains_strict():
    value = connection_string()

    assert "Encrypt=Strict" in value
    assert "ServerCertificate=" in value
    assert "HostNameInCertificate=" not in value
    assert "TrustServerCertificate=" not in value


def test_mandatory_connection():
    value = connection_string(
        encryption_mode="mandatory",
        expected_hostname="sql-test",
    )

    assert "Encrypt=Mandatory" in value
    assert "TrustServerCertificate=No" in value
    assert "HostNameInCertificate={sql-test}" in value
    assert "SERVER={tcp:10.20.30.8,1433}" in value
    assert not any(
        parameter.startswith("ServerCertificate=")
        for parameter in value.split(";")
    )
    assert "ApplicationIntent=ReadOnly" in value
    assert "ConnectRetryCount=0" in value


@pytest.mark.parametrize(
    "mode",
    [
        "",
        "optional",
        "disable",
        "yes",
        "no",
        "Strict",
        None,
        True,
    ],
)
def test_invalid_modes(mode):
    with pytest.raises(
        service.SQLServerProtectedConnectionError
    ):
        connection_string(
            encryption_mode=mode,
        )


@pytest.mark.parametrize(
    "hostname",
    [
        None,
        "",
        "sql_test",
        "sql-test;Encrypt=no",
        "-sql",
        "sql..test",
    ],
)
def test_mandatory_requires_valid_hostname(hostname):
    with pytest.raises(
        service.SQLServerProtectedConnectionError
    ):
        connection_string(
            encryption_mode="mandatory",
            expected_hostname=hostname,
        )


def test_hostname_normalization():
    value = connection_string(
        encryption_mode="mandatory",
        expected_hostname="SQL-TEST",
    )

    assert "HostNameInCertificate={sql-test}" in value


def test_ipv6_pinned_address():
    value = connection_string(
        address="2001:db8::8",
        encryption_mode="mandatory",
        expected_hostname="sql-test",
    )

    assert "SERVER={tcp:[2001:db8::8],1433}" in value


def test_modes_have_distinct_fingerprints(
    policy,
    tmp_path,
):
    certificate = tmp_path / "certificate.pem"

    certificate.write_text(
        "-----BEGIN CERTIFICATE-----\n"
        "YWJj\n"
        "-----END CERTIFICATE-----\n",
        encoding="ascii",
    )

    strict = service.capture_sqlserver_tls_binding(
        replace(
            policy,
            certificate_path=certificate,
        )
    )

    mandatory = service.capture_sqlserver_tls_binding(
        replace(
            policy,
            certificate_path=certificate,
            encryption_mode="mandatory",
        )
    )

    assert strict.certificate == mandatory.certificate
    assert strict.sha256 != mandatory.sha256

    assert strict.sha256 == hashlib.sha256(
        certificate.read_bytes()
    ).hexdigest()


def test_trust_store_contains_configured_ca(binding):
    context = MagicMock()

    context.get_ca_certs.return_value = [
        b"approved-ca"
    ]

    with (
        patch.object(
            service.ssl,
            "PEM_cert_to_DER_cert",
            return_value=b"approved-ca",
        ),
        patch.object(
            service.ssl,
            "create_default_context",
            return_value=context,
        ),
    ):
        service._require_mandatory_trust_store(
            binding
        )


def test_missing_ca_rejected(binding):
    context = MagicMock()

    context.get_ca_certs.return_value = [
        b"different-ca"
    ]

    with (
        patch.object(
            service.ssl,
            "PEM_cert_to_DER_cert",
            return_value=b"approved-ca",
        ),
        patch.object(
            service.ssl,
            "create_default_context",
            return_value=context,
        ),
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            service._require_mandatory_trust_store(
                binding
            )


def test_trust_store_error_sanitized(binding):
    with patch.object(
        service.ssl,
        "PEM_cert_to_DER_cert",
        side_effect=RuntimeError(
            "synthetic-private-path"
        ),
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ) as error:
            service._require_mandatory_trust_store(
                binding
            )

        assert (
            "synthetic-private-path"
            not in str(error.value)
        )


def test_mandatory_connection_revalidates_trust(
    arguments,
    binding,
):
    connection = MagicMock()

    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ),
        patch.object(
            service,
            "_require_mandatory_trust_store",
        ) as trust,
        patch.object(
            service,
            "resolve_approved_sqlserver_ip",
            return_value="10.20.30.8",
        ),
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

        assert trust.call_count == 2

        connect.assert_called_once()

        value = connect.call_args.args[0]

        assert "Encrypt=Mandatory" in value
        assert "TrustServerCertificate=No" in value

        connection.rollback.assert_called_once()
        connection.close.assert_called_once()


def test_no_connection_when_trust_missing(
    arguments,
    binding,
):
    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ),
        patch.object(
            service,
            "_require_mandatory_trust_store",
            side_effect=service.SQLServerProtectedConnectionError(
                "Trust rejected"
            ),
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


def test_no_automatic_fallback(
    arguments,
    binding,
):
    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ),
        patch.object(
            service,
            "_require_mandatory_trust_store",
        ),
        patch.object(
            service,
            "resolve_approved_sqlserver_ip",
            return_value="10.20.30.8",
        ),
        patch.object(
            service.pyodbc,
            "connect",
            side_effect=service.pyodbc.Error(
                "TLS rejected"
            ),
        ) as connect,
        patch.object(service.pyodbc, "pooling", True),
    ):
        with pytest.raises(
            service.SQLServerProtectedConnectionError
        ):
            with service.open_protected_sqlserver_connection(
                **arguments
            ):
                pass

        connect.assert_called_once()


def test_strict_registration_cannot_switch_modes(
    arguments,
    binding,
):
    arguments["verified_trust_sha256"] = (
        hashlib.sha256(
            binding.certificate
        ).hexdigest()
    )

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


def test_trust_change_after_observation(
    arguments,
    binding,
):
    connection = MagicMock()

    with (
        patch.object(
            service,
            "capture_sqlserver_tls_binding",
            return_value=binding,
        ),
        patch.object(
            service,
            "_require_mandatory_trust_store",
            side_effect=[
                None,
                service.SQLServerProtectedConnectionError(
                    "Trust changed"
                ),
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


@pytest.mark.parametrize(
    "mode",
    [
        "optional",
        "disabled",
        "",
        None,
    ],
)
def test_invalid_policy_before_connection(
    arguments,
    mode,
):
    arguments["policy"] = replace(
        arguments["policy"],
        encryption_mode=mode,
    )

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
