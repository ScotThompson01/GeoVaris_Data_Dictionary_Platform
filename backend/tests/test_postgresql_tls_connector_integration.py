"""Trusted PostgreSQL TLS connector boundary contracts.

All driver operations, CA contents, and credentials are synthetic.
No source database connections are performed.
"""

import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.connectors.database.base import DatabaseConnectionConfig
from app.connectors.database.postgresql_connector import (
    PostgreSQLConnector,
)
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBindingError,
    capture_postgresql_tls_binding,
)


CA_BYTES = b"synthetic connector CA bundle\n"

WORKLOADS = [
    "verification",
    "profiling",
    "range",
]


@pytest.fixture
def connector_context(tmp_path, monkeypatch):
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
    )

    observations = []

    connection_context = MagicMock()
    connection = connection_context.__enter__.return_value
    cursor = connection.cursor.return_value.__enter__.return_value

    cursor.fetchone.return_value = (10, 2, 1)

    def connect(**options):
        supplied_path = Path(options["sslrootcert"])

        observations.append(
            SimpleNamespace(
                path=supplied_path,
                ca_bytes=supplied_path.read_bytes(),
                existed_during_connect=supplied_path.is_file(),
                ssl_mode=options.get("sslmode"),
                host_address=options.get("hostaddr"),
                host=options.get("host"),
                gss_mode=options.get("gssencmode"),
                read_only=(
                    "default_transaction_read_only=on"
                    in options.get("options", "")
                ),
            )
        )

        return connection_context

    driver = MagicMock(side_effect=connect)

    monkeypatch.setattr(
        psycopg,
        "connect",
        driver,
    )

    return SimpleNamespace(
        connector=PostgreSQLConnector(),
        config=config,
        ca_path=ca_path,
        binding=binding,
        driver=driver,
        cursor=cursor,
        connection_context=connection_context,
        observations=observations,
        monkeypatch=monkeypatch,
    )


def get_method(context, workload):
    if workload == "verification":
        return context.connector.validate_connection

    if workload == "profiling":
        return context.connector.profile_field

    return context.connector.measure_range


@pytest.mark.parametrize("workload", WORKLOADS)
def test_connector_accepts_trusted_tls_binding(
    connector_context,
    workload,
):
    method = get_method(
        connector_context,
        workload,
    )

    assert "tls_binding" in inspect.signature(
        method
    ).parameters


def invoke(context, workload):
    method = get_method(context, workload)

    # Establish the RED contract without confusing an unsupported
    # keyword argument with successful security enforcement.
    assert "tls_binding" in inspect.signature(
        method
    ).parameters, "Protected TLS binding interface is missing."

    arguments = {
        "config": context.config,
        "tls_binding": context.binding,
    }

    if workload == "verification":
        arguments["password"] = "synthetic-test-password"
        context.cursor.fetchone.return_value = (1,)

    elif workload == "profiling":
        arguments.update(
            schema_name="public",
            object_name="synthetic_table",
            field_name="synthetic_field",
            protected_password=SecretStr(
                "synthetic-test-password"
            ),
        )

        from app.connectors.database import (
            postgresql_profiling,
        )

        context.monkeypatch.setattr(
            postgresql_profiling,
            "require_postgresql_profiling_execution_enabled",
            lambda *args, **kwargs: None,
        )

        context.cursor.fetchone.return_value = (10, 2, None)

    else:
        arguments.update(
            schema_name="public",
            object_name="synthetic_table",
            field_name="synthetic_field",
            min_value=0,
            max_value=100,
            null_allowed=False,
            password="synthetic-test-password",
        )

    return method(**arguments)


@pytest.mark.parametrize("workload", WORKLOADS)
def test_protected_connector_uses_private_bound_ca(
    connector_context,
    workload,
):
    context = connector_context

    invoke(context, workload)

    context.driver.assert_called_once()

    assert len(context.observations) == 1

    observation = context.observations[0]

    assert observation.path != context.ca_path
    assert observation.existed_during_connect is True
    assert observation.ca_bytes == CA_BYTES

    assert observation.ssl_mode == "verify-full"
    assert observation.host_address == "192.0.2.10"
    assert observation.host == "synthetic.example.invalid"
    assert observation.gss_mode == "disable"
    assert observation.read_only is True

    assert not observation.path.exists()
    assert context.ca_path.read_bytes() == CA_BYTES


@pytest.mark.parametrize("workload", WORKLOADS)
def test_protected_connector_rejects_changed_ca_before_driver(
    connector_context,
    workload,
):
    context = connector_context

    context.ca_path.write_bytes(
        b"synthetic replacement CA bundle\n"
    )

    with pytest.raises(PostgreSQLTLSBindingError):
        invoke(context, workload)

    context.driver.assert_not_called()


@pytest.mark.parametrize("workload", WORKLOADS)
def test_protected_connector_removes_private_ca_after_failure(
    connector_context,
    workload,
):
    context = connector_context

    original_connect = context.driver.side_effect

    class SyntheticDriverFailure(RuntimeError):
        pass

    def fail_after_observation(**options):
        original_connect(**options)

        raise SyntheticDriverFailure(
            "Synthetic driver failure."
        )

    context.driver.side_effect = fail_after_observation

    with pytest.raises(SyntheticDriverFailure):
        invoke(context, workload)

    context.driver.assert_called_once()

    assert len(context.observations) == 1

    observation = context.observations[0]

    assert observation.path != context.ca_path
    assert observation.existed_during_connect is True
    assert not observation.path.exists()

    assert context.ca_path.read_bytes() == CA_BYTES
