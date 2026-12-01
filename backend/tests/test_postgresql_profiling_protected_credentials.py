"""Offline security tests for protected PostgreSQL profiling credentials.

All passwords and connection details in this module are synthetic.
The PostgreSQL driver is mocked for every profiling execution.
"""

from dataclasses import replace
from unittest.mock import patch
from app.connectors.database import postgresql_profiling as profiling

import psycopg
import pytest
from pathlib import Path
import hashlib
from app.core.config import settings as tls_settings
from app.services.postgresql_tls_binding import PostgreSQLTLSBindingError, capture_postgresql_tls_binding
from pydantic import SecretStr

from app.connectors.database.base import DatabaseConnectionConfig
from app.connectors.database.postgresql_connector import PostgreSQLConnector
from app.connectors.database.postgresql_profiling import (
    profile_postgresql_field,
)
from app.core.config import settings
from app.services.postgresql_profiling_execution_policy import (
    PostgreSQLProfilingExecutionDisabledError,
)


DRIVER = (
    "app.connectors.database.postgresql_profiling.psycopg.connect"
)

SYNTHETIC_PASSWORD = "synthetic-protected-test-only"


@pytest.fixture
def config():
    return DatabaseConnectionConfig(
        host="synthetic.invalid",
        port=5432,
        database="synthetic",
        username="synthetic_reader",
        ssl_mode="verify-full",
        host_address="192.0.2.10",
    )


@pytest.fixture
def protected_password():
    return SecretStr(SYNTHETIC_PASSWORD)


@pytest.fixture
def arguments(config, compatibility_tls):
    return {
        "config": config,
        "schema_name": "public",
        "object_name": "synthetic_customers",
        "field_name": "customer_id",
        "tls_binding": compatibility_tls,
    }


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(
        settings,
        "postgresql_profiling_execution_enabled",
        True,
    )


@pytest.fixture
def driver(compatibility_tls):
    with patch(DRIVER) as connect:
        connection = connect.return_value.__enter__.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (100, 5, 80)
        def observe(**options):
            if options.get("gssencmode") == "disable":
                path = Path(options["sslrootcert"])
                assert str(path) != compatibility_tls.ca_path
                assert hashlib.sha256(path.read_bytes()).hexdigest() == compatibility_tls.ca_sha256
            return connect.return_value
        connect.side_effect = observe
        yield connect, cursor


@pytest.fixture(params=["connector", "function"])
def invoke(request):
    if request.param == "connector":
        return PostgreSQLConnector().profile_field
    return profile_postgresql_field


def test_connector_forwards_original_protected_password(
    arguments, protected_password, enabled
):
    target = (
        "app.connectors.database.postgresql_profiling."
        "profile_postgresql_field"
    )

    with patch(target) as profile:
        PostgreSQLConnector().profile_field(
            **arguments,
            protected_password=protected_password,
        )

    profile.assert_called_once()
    assert (
        profile.call_args.kwargs["protected_password"]
        is protected_password
    )


def test_protected_password_reaches_driver(
    invoke, arguments, protected_password, enabled, driver
):
    connect, _ = driver

    result = invoke(
        **arguments,
        protected_password=protected_password,
        include_distinct=True,
    )

    connect.assert_called_once()
    assert connect.call_args.kwargs["password"] == SYNTHETIC_PASSWORD
    assert result.row_count == 100
    assert result.null_count == 5
    assert result.distinct_count == 80


def test_protected_options_never_receive_plaintext(
    invoke, arguments, protected_password, enabled, driver
):
    connect, _ = driver
    original = profiling.protected_postgresql_connection_options

    with patch.object(
        profiling,
        "protected_postgresql_connection_options",
        side_effect=original,
    ) as options:
        invoke(
            **arguments,
            protected_password=protected_password,
        )

    options.assert_called_once()
    assert SYNTHETIC_PASSWORD not in repr(options.call_args)
    assert connect.call_args.kwargs["password"] == SYNTHETIC_PASSWORD


def test_plaintext_extracted_once_at_driver_boundary(
    invoke, arguments, protected_password, enabled, driver
):
    connect, _ = driver
    events = []
    original_extract = SecretStr.get_secret_value
    original_options = profiling.protected_postgresql_connection_options

    def build_options(*args, **kwargs):
        events.append("options")
        return original_options(*args, **kwargs)

    def extract(secret):
        assert secret is protected_password
        events.append("extract")
        return original_extract(secret)

    def open_connection(**kwargs):
        events.append("driver")
        assert kwargs["password"] == SYNTHETIC_PASSWORD
        return connect.return_value

    connect.side_effect = open_connection

    with patch.object(
        profiling,
        "protected_postgresql_connection_options",
        build_options,
    ):
        with patch.object(SecretStr, "get_secret_value", extract):
            invoke(
                **arguments,
                protected_password=protected_password,
            )

    assert events == ["options", "extract", "driver"]


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(" leading", id="leading-space"),
        pytest.param("trailing ", id="trailing-space"),
        pytest.param("   ", id="whitespace-only"),
        pytest.param("CaseSensitive", id="mixed-case"),
        pytest.param("quotes-'\"-\\", id="punctuation"),
        pytest.param("line\nbreak", id="newline"),
        pytest.param("\u00e9\u4e2d", id="unicode"),
        pytest.param("e\u0301", id="combining-character"),
    ],
)
def test_protected_password_preserved_exactly(
    invoke, arguments, enabled, driver, value
):
    connect, _ = driver

    invoke(
        **arguments,
        protected_password=SecretStr(value),
    )

    assert connect.call_args.kwargs["password"] == value


def test_disabled_execution_rejects_protected_password(
    invoke, arguments, protected_password, monkeypatch, driver
):
    connect, _ = driver

    monkeypatch.setattr(
        settings,
        "postgresql_profiling_execution_enabled",
        False,
    )

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(PostgreSQLProfilingExecutionDisabledError):
            invoke(
                **arguments,
                protected_password=protected_password,
            )

    extract.assert_not_called()
    connect.assert_not_called()


class DerivedSecret(SecretStr):
    """Unexpected credential subclass."""


@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param(SecretStr(""), id="empty-secret"),
        pytest.param("synthetic-invalid", id="plain-string"),
        pytest.param(b"synthetic-invalid", id="bytes"),
        pytest.param(123, id="integer"),
        pytest.param(False, id="boolean"),
        pytest.param(object(), id="arbitrary-object"),
        pytest.param(
            DerivedSecret("synthetic-invalid"),
            id="secret-subclass",
        ),
    ],
)
def test_invalid_protected_password_rejected(
    invoke, arguments, enabled, driver, invalid
):
    connect, _ = driver

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(ValueError):
            invoke(
                **arguments,
                protected_password=invalid,
            )

    extract.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "legacy",
    [
        pytest.param("synthetic-legacy", id="nonempty-legacy"),
        pytest.param("", id="empty-legacy"),
    ],
)
def test_conflicting_passwords_rejected(
    invoke, arguments, protected_password, enabled, driver, legacy
):
    connect, _ = driver

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(ValueError):
            invoke(
                **arguments,
                password=legacy,
                protected_password=protected_password,
            )

    extract.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "mode",
    [None, "disable", "prefer", "require", "verify-ca"],
)
def test_protected_path_requires_verify_full(
    invoke, arguments, protected_password, enabled, driver, mode
):
    connect, _ = driver
    arguments["config"] = replace(
        arguments["config"],
        ssl_mode=mode,
    )

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(ValueError):
            invoke(
                **arguments,
                protected_password=protected_password,
            )

    extract.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "address",
    [None, "", "not-an-ip", "192.0.2.10,192.0.2.11"],
)
def test_protected_path_requires_single_pinned_ip(
    invoke, arguments, protected_password, enabled, driver, address
):
    connect, _ = driver
    arguments["config"] = replace(
        arguments["config"],
        host_address=address,
    )

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(ValueError):
            invoke(
                **arguments,
                protected_password=protected_password,
            )

    extract.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "certificate",
    [None, "", "   "],
)
def test_protected_path_requires_explicit_certificate(
    invoke, arguments, protected_password, enabled, driver, certificate
):
    connect, _ = driver
    arguments["tls_binding"] = certificate

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(PostgreSQLTLSBindingError):
            invoke(
                **arguments,
                protected_password=protected_password,
            )

    extract.assert_not_called()
    connect.assert_not_called()


def test_protected_path_preserves_tls_and_read_only_options(
    invoke, arguments, protected_password, enabled, driver
):
    connect, cursor = driver

    invoke(
        **arguments,
        protected_password=protected_password,
        statement_timeout_ms=12000,
        include_distinct=True,
    )

    options = connect.call_args.kwargs

    assert options["host"] == "synthetic.invalid"
    assert options["hostaddr"] == "192.0.2.10"
    assert options["sslmode"] == "verify-full"
    assert options["sslrootcert"] != arguments["tls_binding"].ca_path
    assert not Path(options["sslrootcert"]).exists()
    assert options["user"] == "synthetic_reader"
    assert options["options"] == "-c default_transaction_read_only=on"

    calls = cursor.execute.call_args_list

    assert calls[0].args[0] == "SET TRANSACTION READ ONLY"
    assert calls[1].args[1] == ("12000",)
    assert "COUNT(DISTINCT" in calls[2].args[0].as_string()


def test_invalid_timeout_rejected_before_extraction(
    invoke, arguments, protected_password, enabled, driver
):
    connect, _ = driver

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(ValueError):
            invoke(
                **arguments,
                protected_password=protected_password,
                statement_timeout_ms=0,
            )

    extract.assert_not_called()
    connect.assert_not_called()


def test_driver_failure_is_sanitized_without_retry(
    invoke, arguments, protected_password, enabled, driver, caplog
):
    connect, _ = driver

    connect.side_effect = psycopg.OperationalError(
        SYNTHETIC_PASSWORD
    )

    with pytest.raises(
        ConnectionError,
        match="PostgreSQL field profiling failed",
    ) as error:
        invoke(
            **arguments,
            protected_password=protected_password,
        )

    connect.assert_called_once()
    assert SYNTHETIC_PASSWORD not in str(error.value)
    assert SYNTHETIC_PASSWORD not in caplog.text
    assert error.value.__suppress_context__ is True


def test_success_does_not_log_password(
    invoke, arguments, protected_password, enabled, driver, caplog
):
    result = invoke(
        **arguments,
        protected_password=protected_password,
    )

    assert SYNTHETIC_PASSWORD not in caplog.text
    assert SYNTHETIC_PASSWORD not in repr(result)


def test_legacy_password_remains_compatible(
    invoke, arguments, monkeypatch, driver
):
    arguments.pop("tls_binding")
    arguments["ssl_root_cert"] = "/synthetic/trusted-ca.pem"
    connect, _ = driver

    monkeypatch.setattr(
        settings,
        "postgresql_profiling_execution_enabled",
        False,
    )

    result = invoke(
        **arguments,
        password="synthetic-legacy",
    )

    assert connect.call_args.kwargs["password"] == "synthetic-legacy"
    assert result.row_count == 100


def test_legacy_password_omission_remains_compatible(
    invoke, arguments, driver
):
    arguments.pop("tls_binding")
    arguments["ssl_root_cert"] = "/synthetic/trusted-ca.pem"
    connect, _ = driver

    result = invoke(**arguments)

    assert connect.call_args.kwargs["password"] is None
    assert result.row_count == 100


# Supplemental boundary coverage established in Step 1558F.2.


@pytest.mark.parametrize(
    "field,value",
    [
        pytest.param("username", None, id="username-missing"),
        pytest.param("username", "", id="username-empty"),
        pytest.param("username", "   ", id="username-whitespace"),
        pytest.param("username", "reader\x00", id="username-nul"),
        pytest.param("username", 123, id="username-nonstring"),
        pytest.param(
            "connect_timeout_seconds", 0, id="connect-timeout-zero"
        ),
        pytest.param(
            "connect_timeout_seconds", -1, id="connect-timeout-negative"
        ),
        pytest.param(
            "connect_timeout_seconds", True, id="connect-timeout-boolean"
        ),
        pytest.param(
            "connect_timeout_seconds", 1.5, id="connect-timeout-fractional"
        ),
        pytest.param(
            "connect_timeout_seconds", "10", id="connect-timeout-string"
        ),
        pytest.param(
            "host_address", "fe80::1%eth0", id="scoped-ipv6"
        ),
        pytest.param(
            "host_address", 123, id="nonstring-ip"
        ),
    ],
)
def test_supplemental_invalid_configuration_rejected(
    invoke,
    arguments,
    protected_password,
    enabled,
    driver,
    field,
    value,
):
    connect, _ = driver

    arguments["config"] = replace(
        arguments["config"],
        **{field: value},
    )

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(ValueError):
            invoke(
                **arguments,
                protected_password=protected_password,
            )

    extract.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        pytest.param(
            "statement_timeout_ms", True, id="statement-timeout-boolean"
        ),
        pytest.param(
            "statement_timeout_ms", 1.5, id="statement-timeout-fractional"
        ),
        pytest.param(
            "statement_timeout_ms", "1000", id="statement-timeout-string"
        ),
        pytest.param(
            "statement_timeout_ms", 300001, id="statement-timeout-excessive"
        ),
        pytest.param(
            "ssl_root_cert", "system", id="certificate-system"
        ),
        pytest.param(
            "ssl_root_cert", "/test/ca\x00.pem", id="certificate-nul"
        ),
        pytest.param(
            "ssl_root_cert", 123, id="certificate-nonstring"
        ),
        pytest.param(
            "config", object(), id="invalid-config"
        ),
        pytest.param(
            "schema_name", "", id="empty-schema"
        ),
        pytest.param(
            "object_name", "", id="empty-object"
        ),
        pytest.param(
            "field_name", "", id="empty-field"
        ),
    ],
)
def test_supplemental_invalid_arguments_rejected(
    invoke,
    arguments,
    protected_password,
    enabled,
    driver,
    field,
    value,
):
    connect, _ = driver

    arguments[field] = value

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(PostgreSQLTLSBindingError if field == "ssl_root_cert" else ValueError):
            invoke(
                **arguments,
                protected_password=protected_password,
            )

    extract.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "gate",
    [
        pytest.param(False, id="gate-false"),
        pytest.param(None, id="gate-none"),
        pytest.param(1, id="gate-integer"),
        pytest.param("true", id="gate-string"),
    ],
)
def test_supplemental_gate_requires_literal_true(
    invoke,
    arguments,
    protected_password,
    monkeypatch,
    driver,
    gate,
):
    connect, _ = driver

    monkeypatch.setattr(
        settings,
        "postgresql_profiling_execution_enabled",
        gate,
    )

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(
            PostgreSQLProfilingExecutionDisabledError
        ):
            invoke(
                **arguments,
                protected_password=protected_password,
            )

    extract.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "address",
    [
        pytest.param("192.0.2.10", id="ipv4"),
        pytest.param("2001:db8::10", id="ipv6"),
    ],
)
def test_supplemental_tls_gss_and_pinned_address(
    invoke,
    arguments,
    protected_password,
    enabled,
    driver,
    address,
):
    connect, _ = driver

    arguments["config"] = replace(
        arguments["config"],
        host_address=address,
    )

    result = invoke(
        **arguments,
        protected_password=protected_password,
        include_distinct=True,
    )

    connect.assert_called_once()

    options = connect.call_args.kwargs

    assert options["gssencmode"] == "disable"
    assert options["sslmode"] == "verify-full"
    assert options["hostaddr"] == address
    assert options["host"] == "synthetic.invalid"
    assert options["sslrootcert"] != arguments["tls_binding"].ca_path
    assert not Path(options["sslrootcert"]).exists()
    assert options["connect_timeout"] == 10
    assert options["options"] == "-c default_transaction_read_only=on"
    assert options["password"] == SYNTHETIC_PASSWORD
    assert result.row_count == 100
    assert result.null_count == 5
    assert result.distinct_count == 80


@pytest.mark.parametrize(
    "gate,expected_error",
    [
        pytest.param(
            False,
            PostgreSQLProfilingExecutionDisabledError,
            id="execution-disabled",
        ),
        pytest.param(
            True,
            ValueError,
            id="execution-enabled",
        ),
    ],
)
@pytest.mark.parametrize(
    "legacy_password",
    [
        pytest.param(None, id="no-legacy-password"),
        pytest.param(
            "synthetic-legacy-only",
            id="legacy-password-present",
        ),
    ],
)
def test_supplemental_explicit_none_never_falls_back(
    invoke,
    arguments,
    monkeypatch,
    driver,
    gate,
    expected_error,
    legacy_password,
):
    connect, _ = driver

    monkeypatch.setattr(
        settings,
        "postgresql_profiling_execution_enabled",
        gate,
    )

    with patch.object(
        SecretStr,
        "get_secret_value",
        side_effect=AssertionError("Unexpected extraction"),
    ) as extract:
        with pytest.raises(expected_error):
            invoke(
                **arguments,
                password=legacy_password,
                protected_password=None,
            )

    extract.assert_not_called()
    connect.assert_not_called()

@pytest.fixture
def compatibility_tls(tmp_path, monkeypatch):
    ca = tmp_path / "compatibility-ca.pem"
    ca.write_bytes(b"synthetic compatibility CA")
    monkeypatch.setattr(tls_settings, "postgresql_verification_ssl_root_cert", str(ca))
    return capture_postgresql_tls_binding(settings=tls_settings)
