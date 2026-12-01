"""Security contracts for shared protected PostgreSQL options.

All certificates and connection details are synthetic.
No database connections are performed.
"""

import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg
import pytest

from app.connectors.database.base import DatabaseConnectionConfig
from app.connectors.database.postgresql_protected_connection import (
    protected_postgresql_connection_options,
)
from app.core.config import settings
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBindingError,
    capture_postgresql_tls_binding,
)


CA_BYTES = b"synthetic protected connection CA bundle\n"


@pytest.fixture
def context(tmp_path, monkeypatch):
    ca_path = tmp_path / "configured-ca.pem"
    ca_path.write_bytes(CA_BYTES)

    monkeypatch.setattr(
        settings,
        "postgresql_verification_ssl_root_cert",
        str(ca_path),
    )

    binding = capture_postgresql_tls_binding(
        settings=settings,
    )

    config = DatabaseConnectionConfig(
        host="synthetic.example.invalid",
        port=5432,
        database="synthetic_database",
        username="synthetic_reader",
        ssl_mode="verify-full",
        host_address="192.0.2.10",
        connect_timeout_seconds=10,
    )

    driver = Mock(
        side_effect=AssertionError(
            "Shared options must not initiate database connections."
        )
    )

    monkeypatch.setattr(psycopg, "connect", driver)

    yield SimpleNamespace(
        ca_path=ca_path,
        binding=binding,
        config=config,
        driver=driver,
    )

    driver.assert_not_called()


def open_options(context, **overrides):
    arguments = {
        "config": context.config,
        "tls_binding": context.binding,
    }

    arguments.update(overrides)

    return protected_postgresql_connection_options(
        **arguments
    )


def assert_rejected(context, **overrides):
    with pytest.raises(PostgreSQLTLSBindingError):
        with open_options(context, **overrides):
            pytest.fail(
                "Invalid protected options were yielded."
            )

    context.driver.assert_not_called()


def test_protected_connection_options(context):
    with open_options(context) as options:
        private_path = Path(options["sslrootcert"])

        assert options == {
            "host": "synthetic.example.invalid",
            "hostaddr": "192.0.2.10",
            "port": 5432,
            "dbname": "synthetic_database",
            "user": "synthetic_reader",
            "connect_timeout": 10,
            "sslmode": "verify-full",
            "sslrootcert": str(private_path),
            "gssencmode": "disable",
            "options": "-c default_transaction_read_only=on",
        }

        assert private_path != context.ca_path
        assert private_path.read_bytes() == CA_BYTES

    assert not private_path.exists()
    assert context.ca_path.read_bytes() == CA_BYTES


@pytest.mark.parametrize(
    "invalid_binding",
    [
        None,
        "",
        {},
        SimpleNamespace(
            ca_path="/synthetic/ca.pem",
            ca_sha256="0" * 64,
        ),
    ],
)
def test_invalid_binding_rejected(
    context,
    invalid_binding,
):
    assert_rejected(
        context,
        tls_binding=invalid_binding,
    )


@pytest.mark.parametrize(
    "caller_ca",
    [
        "/synthetic/untrusted.pem",
        "system",
        "",
        123,
    ],
)
def test_caller_ca_path_rejected(context, caller_ca):
    assert_rejected(
        context,
        ssl_root_cert=caller_ca,
    )


@pytest.mark.parametrize(
    "mode",
    [
        None,
        "disable",
        "prefer",
        "require",
        "verify-ca",
    ],
)
def test_insecure_tls_mode_rejected(context, mode):
    assert_rejected(
        context,
        config=replace(
            context.config,
            ssl_mode=mode,
        ),
    )


@pytest.mark.parametrize(
    "address",
    [
        None,
        "",
        " ",
        "not-an-ip",
        "192.0.2.10,192.0.2.11",
        "fe80::1%eth0",
        "999.999.999.999",
        123,
    ],
)
def test_invalid_pinned_address_rejected(
    context,
    address,
):
    assert_rejected(
        context,
        config=replace(
            context.config,
            host_address=address,
        ),
    )


@pytest.mark.parametrize(
    "address",
    [
        "192.0.2.20",
        "2001:db8::20",
    ],
)
def test_valid_pinned_address_preserved(
    context,
    address,
):
    config = replace(
        context.config,
        host_address=address,
    )

    with open_options(
        context,
        config=config,
    ) as options:
        assert options["hostaddr"] == address
        assert options["host"] == context.config.host
        assert options["sslmode"] == "verify-full"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("host", ""),
        ("host", " "),
        ("host", "first.invalid,second.invalid"),
        ("host", "/var/run/postgresql"),
        ("host", "invalid\x00host"),
        ("database", ""),
        ("username", ""),
        ("username", "invalid\x00user"),
        ("port", 0),
        ("port", 65536),
        ("port", True),
        ("connect_timeout_seconds", 0),
        ("connect_timeout_seconds", True),
    ],
)
def test_invalid_configuration_rejected(
    context,
    field,
    value,
):
    config = replace(
        context.config,
        **{field: value},
    )

    assert_rejected(
        context,
        config=config,
    )


def test_changed_ca_contents_rejected(context):
    context.ca_path.write_bytes(
        b"synthetic replacement CA bundle\n"
    )

    assert_rejected(context)


def test_missing_ca_rejected(context):
    context.ca_path.unlink()

    assert_rejected(context)


def test_changed_ca_path_rejected(
    context,
    tmp_path,
    monkeypatch,
):
    replacement = tmp_path / "replacement-ca.pem"
    replacement.write_bytes(CA_BYTES)

    monkeypatch.setattr(
        settings,
        "postgresql_verification_ssl_root_cert",
        str(replacement),
    )

    assert_rejected(context)


def test_private_ca_permissions(context):
    with open_options(context) as options:
        private_path = Path(options["sslrootcert"])

        assert stat.S_IMODE(
            private_path.stat().st_mode
        ) == 0o600

        assert stat.S_IMODE(
            private_path.parent.stat().st_mode
        ) == 0o700

    assert not private_path.exists()
    assert not private_path.parent.exists()


def test_private_ca_survives_until_context_exit(context):
    with open_options(context) as options:
        private_path = Path(options["sslrootcert"])

        assert private_path.is_file()

        context.ca_path.write_bytes(
            b"synthetic replacement after materialization\n"
        )

        assert private_path.read_bytes() == CA_BYTES

    assert not private_path.exists()
    assert not private_path.parent.exists()


def test_private_ca_cleanup_after_consumer_failure(context):
    class SyntheticConsumerFailure(RuntimeError):
        pass

    with pytest.raises(SyntheticConsumerFailure):
        with open_options(context) as options:
            private_path = Path(options["sslrootcert"])

            assert private_path.read_bytes() == CA_BYTES

            raise SyntheticConsumerFailure(
                "Synthetic consumer failure."
            )

    assert not private_path.exists()
    assert not private_path.parent.exists()
    assert context.ca_path.read_bytes() == CA_BYTES


def test_shared_options_exclude_credentials(context):
    with open_options(context) as options:
        assert "password" not in options
        assert "passfile" not in options
        assert "sslpassword" not in options
        assert "sslkey" not in options
        assert "sslcert" not in options
        assert "service" not in options
        assert "servicefile" not in options
        assert "tls_binding" not in options
        assert "ca_sha256" not in options
