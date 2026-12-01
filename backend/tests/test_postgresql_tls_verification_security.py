"""Supplemental PostgreSQL verification security contracts.

All database sessions and source connections are simulated.
Certificate contents are synthetic and contain no client data.
"""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.api.routes import postgresql_connections as routes
from app.connectors.database.postgresql_connector import (
    PostgreSQLConnector,
)
from app.core.config import settings
from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBindingError,
)

from test_postgresql_tls_verification_integration import (
    CA_BYTES,
    CA_SHA256,
    verify,
    verification_context,
)


@pytest.mark.parametrize(
    "trust_change",
    [
        "changed-contents",
        "changed-path",
        "removed-file",
    ],
)
def test_trust_change_during_verification_rejects_new_evidence(
    verification_context,
    trust_change,
):
    context = verification_context

    previous_timestamp = context.identity.verified_at
    previous_revision = context.identity.connection_revision
    previous_fingerprint = context.identity.verified_ca_sha256

    private_paths = []

    def change_trust_during_connection(**options):
        private_path = Path(options["sslrootcert"])
        private_paths.append(private_path)

        assert private_path != context.ca_path
        assert private_path.read_bytes() == CA_BYTES
        assert options["sslmode"] == "verify-full"
        assert options["hostaddr"] == "192.0.2.10"
        assert options["gssencmode"] == "disable"
        assert "default_transaction_read_only=on" in options["options"]

        if trust_change == "changed-contents":
            context.ca_path.write_bytes(
                b"synthetic replacement CA contents\n"
            )

        elif trust_change == "changed-path":
            replacement_path = (
                context.ca_path.parent / "replacement-ca.pem"
            )

            # Identical bytes at a different configured path must
            # still invalidate the original runtime binding.
            replacement_path.write_bytes(CA_BYTES)

            context.monkeypatch.setattr(
                settings,
                "postgresql_verification_ssl_root_cert",
                str(replacement_path),
            )

        elif trust_change == "removed-file":
            context.ca_path.unlink()

        # The active connection must retain its original private CA.
        assert private_path.read_bytes() == CA_BYTES

        connection = MagicMock()
        cursor = connection.__enter__.return_value.cursor.return_value
        cursor.__enter__.return_value.fetchone.return_value = (1,)

        def close_connection(*args):
            assert private_path.is_file()
            assert private_path.read_bytes() == CA_BYTES
            return False

        connection.__exit__.side_effect = close_connection
        return connection

    context.monkeypatch.setattr(
        "app.connectors.database.postgresql_connector.psycopg.connect",
        change_trust_during_connection,
    )

    with pytest.raises(PostgreSQLTLSBindingError):
        verify(context)

    assert len(private_paths) == 1
    assert not private_paths[0].exists()

    assert context.identity.connection_revision == previous_revision
    assert context.identity.verified_ca_sha256 == previous_fingerprint
    assert context.identity.verified_at == previous_timestamp
    assert context.identity.is_verified is True

    context.db.commit.assert_not_called()
    context.db.refresh.assert_not_called()

    # One rollback ends the initial read transaction.
    # Another rollback releases the failed locked transaction.
    assert context.db.rollback.call_count == 2


@pytest.fixture
def route_context(monkeypatch):
    source_id = uuid4()

    source = SimpleNamespace(
        id=source_id,
        project_id=uuid4(),
        source_type="postgresql",
        connection_mode="database",
        is_active=True,
    )

    identity = SimpleNamespace(
        data_source_id=source_id,
        host="synthetic.example.invalid",
        port=5432,
        database_name="synthetic_database",
        connection_revision=4,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_ca_sha256=CA_SHA256,
    )

    db = Mock()

    def get_record(model, record_id):
        assert record_id == source_id

        if model is routes.DataSource:
            return source

        if model is routes.PostgreSQLConnectionIdentity:
            return identity

        raise AssertionError("Unexpected model lookup.")

    db.get.side_effect = get_record
    db.scalar.return_value = source

    session = SimpleNamespace(
        user=SimpleNamespace(id=uuid4()),
    )

    manager_check = Mock()

    monkeypatch.setattr(
        routes,
        "require_data_source_connection_manager",
        manager_check,
    )

    return SimpleNamespace(
        source_id=source_id,
        source=source,
        identity=identity,
        db=db,
        session=session,
        manager_check=manager_check,
        monkeypatch=monkeypatch,
    )


def update_destination(context, **changes):
    identity = context.identity

    values = {
        "host": identity.host,
        "port": identity.port,
        "database_name": identity.database_name,
        "expected_current_host": identity.host,
        "expected_current_port": identity.port,
        "expected_current_database_name": identity.database_name,
    }

    values.update(changes)

    return routes.put_postgresql_connection_identity(
        data_source_id=context.source_id,
        payload=SimpleNamespace(**values),
        db=context.db,
        session=context.session,
    )


@pytest.mark.parametrize(
    ("field", "new_value"),
    [
        ("host", "replacement.example.invalid"),
        ("port", 5433),
        ("database_name", "replacement_database"),
    ],
)
def test_destination_change_clears_tls_verification_evidence(
    route_context,
    field,
    new_value,
):
    context = route_context

    result = update_destination(
        context,
        **{field: new_value},
    )

    assert result is context.identity
    assert getattr(result, field) == new_value

    assert result.connection_revision == 5
    assert result.is_verified is False
    assert result.verified_at is None
    assert result.verified_ca_sha256 is None

    context.manager_check.assert_called_once()
    context.db.commit.assert_called_once()
    context.db.refresh.assert_called_once_with(result)


def test_unchanged_destination_preserves_tls_verification_evidence(
    route_context,
):
    context = route_context

    previous_timestamp = context.identity.verified_at

    result = update_destination(context)

    assert result is context.identity
    assert result.connection_revision == 4
    assert result.is_verified is True
    assert result.verified_at == previous_timestamp
    assert result.verified_ca_sha256 == CA_SHA256

    context.manager_check.assert_called_once()
    context.db.commit.assert_called_once()


def test_tls_binding_failure_returns_sanitized_http_503(
    route_context,
):
    context = route_context

    sensitive_path = "/synthetic/private/trusted-ca.pem"
    sensitive_contents = "SYNTHETIC_PRIVATE_CA_CONTENTS"
    synthetic_password = "synthetic-test-password"

    verification_failure = Mock(
        side_effect=PostgreSQLTLSBindingError(
            f"{sensitive_path}: {sensitive_contents}"
        )
    )

    context.monkeypatch.setattr(
        routes,
        "verify_postgresql_connection",
        verification_failure,
    )

    payload = SimpleNamespace(
        username="synthetic_reader",
        password=SecretStr(synthetic_password),
        connect_timeout_seconds=10,
    )

    with pytest.raises(HTTPException) as exc:
        routes.verify_postgresql_connection_route(
            data_source_id=context.source_id,
            payload=payload,
            db=context.db,
            session=context.session,
        )

    assert exc.value.status_code == 503

    assert exc.value.detail == (
        "PostgreSQL connection verification is unavailable."
    )

    assert sensitive_path not in exc.value.detail
    assert sensitive_contents not in exc.value.detail
    assert synthetic_password not in exc.value.detail
    assert exc.value.__suppress_context__ is True

    context.manager_check.assert_called_once()
    verification_failure.assert_called_once()
    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()

    assert context.identity.connection_revision == 4
    assert context.identity.verified_ca_sha256 == CA_SHA256
