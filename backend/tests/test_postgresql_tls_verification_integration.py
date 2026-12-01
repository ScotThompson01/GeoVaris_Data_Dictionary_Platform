"""Trusted PostgreSQL verification and CA rotation contracts.

Database sessions and connector operations are simulated.
No real database connections or DNS requests are performed.
"""

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest

from app.core.config import settings
from app.services import postgresql_connection_verification as verification
from app.services import postgresql_verification_policy as policy
from app.connectors.database.postgresql_connector import (
    PostgreSQLConnector,
)


CA_BYTES = b"synthetic verification CA bundle\n"
CA_SHA256 = hashlib.sha256(CA_BYTES).hexdigest()

PREVIOUS_CA_SHA256 = hashlib.sha256(
    b"synthetic previous CA bundle\n"
).hexdigest()


@pytest.fixture
def verification_context(tmp_path, monkeypatch):
    ca_path = tmp_path / "configured-ca.pem"
    ca_path.write_bytes(CA_BYTES)

    monkeypatch.setattr(
        settings,
        "postgresql_verification_ssl_root_cert",
        str(ca_path),
    )

    def allow_policy(*args, **kwargs):
        return None

    def resolve_destination(*args, **kwargs):
        return "192.0.2.10"

    replacements = {
        "require_postgresql_verification_configuration": allow_policy,
        "require_approved_postgresql_destination": allow_policy,
        "resolve_approved_postgresql_ip": resolve_destination,
    }

    for name, replacement in replacements.items():
        monkeypatch.setattr(
            policy,
            name,
            replacement,
        )

        if hasattr(verification, name):
            monkeypatch.setattr(
                verification,
                name,
                replacement,
            )

    source_id = uuid4()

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
    db.get.return_value = identity

    query = Mock()

    query.filter.return_value = query
    query.filter_by.return_value = query
    query.execution_options.return_value = query
    query.with_for_update.return_value = query
    query.one_or_none.return_value = identity

    db.query.return_value = query

    observations = []

    def connect(**options):
        supplied_path = Path(options["sslrootcert"])

        assert options["gssencmode"] == "disable"
        assert options["host"] == identity.host
        assert "default_transaction_read_only=on" in options["options"]

        observations.append(
            SimpleNamespace(
                path=supplied_path,
                ca_bytes=supplied_path.read_bytes(),
                existed_during_call=supplied_path.is_file(),
                config=SimpleNamespace(
                    ssl_mode=options["sslmode"],
                    host_address=options["hostaddr"],
                ),
            )
        )

        connection = MagicMock()
        cursor = connection.__enter__.return_value.cursor.return_value
        cursor.__enter__.return_value.fetchone.return_value = (1,)

        def close_connection(*args):
            assert supplied_path.is_file()
            assert supplied_path.read_bytes() == CA_BYTES
            return False

        connection.__exit__.side_effect = close_connection
        return connection

    monkeypatch.setattr(
        "app.connectors.database.postgresql_connector.psycopg.connect",
        connect,
    )

    return SimpleNamespace(
        db=db,
        identity=identity,
        source_id=source_id,
        ca_path=ca_path,
        observations=observations,
        monkeypatch=monkeypatch,
    )


def verify(context):
    return verification.verify_postgresql_connection(
        context.db,
        data_source_id=context.source_id,
        username="synthetic_reader",
        password="synthetic-test-password",
    )


def test_successful_verification_persists_ca_fingerprint(
    verification_context,
):
    context = verification_context

    context.identity.is_verified = False
    context.identity.verified_at = None
    context.identity.verified_ca_sha256 = None

    verify(context)

    assert context.identity.is_verified is True
    assert context.identity.verified_at is not None
    assert context.identity.verified_ca_sha256 == CA_SHA256

    context.db.commit.assert_called_once()


def test_legacy_reverification_invalidates_previous_revision(
    verification_context,
):
    context = verification_context

    context.identity.verified_ca_sha256 = None

    verify(context)

    assert context.identity.connection_revision == 5
    assert context.identity.verified_ca_sha256 == CA_SHA256

    context.db.commit.assert_called_once()


def test_same_ca_reverification_preserves_revision(
    verification_context,
):
    context = verification_context

    verify(context)

    assert context.identity.connection_revision == 4
    assert context.identity.verified_ca_sha256 == CA_SHA256

    context.db.commit.assert_called_once()


def test_changed_ca_reverification_increments_revision(
    verification_context,
):
    context = verification_context

    context.identity.verified_ca_sha256 = (
        PREVIOUS_CA_SHA256
    )

    verify(context)

    assert context.identity.connection_revision == 5
    assert context.identity.verified_ca_sha256 == CA_SHA256

    context.db.commit.assert_called_once()


def test_verification_uses_private_ca_copy(
    verification_context,
):
    context = verification_context

    verify(context)

    assert len(context.observations) == 1

    observation = context.observations[0]

    assert observation.path != context.ca_path
    assert observation.existed_during_call is True
    assert observation.ca_bytes == CA_BYTES
    assert observation.config.ssl_mode == "verify-full"
    assert observation.config.host_address == "192.0.2.10"

    assert context.ca_path.read_bytes() == CA_BYTES


def test_verification_removes_private_ca_after_use(
    verification_context,
):
    context = verification_context

    verify(context)

    assert len(context.observations) == 1

    observation = context.observations[0]

    assert not observation.path.exists()
    assert context.ca_path.is_file()
    assert context.ca_path.read_bytes() == CA_BYTES


def test_failed_verification_does_not_commit_new_tls_evidence(
    verification_context,
):
    context = verification_context

    context.identity.verified_ca_sha256 = (
        PREVIOUS_CA_SHA256
    )

    previous_timestamp = context.identity.verified_at

    class SyntheticConnectorFailure(RuntimeError):
        pass

    def fail_connection(*args, **kwargs):
        raise SyntheticConnectorFailure(
            "Synthetic verification failure."
        )

    context.monkeypatch.setattr(
        PostgreSQLConnector,
        "validate_connection",
        fail_connection,
    )

    with pytest.raises(SyntheticConnectorFailure):
        verify(context)

    assert context.identity.connection_revision == 4
    assert context.identity.verified_ca_sha256 == (
        PREVIOUS_CA_SHA256
    )
    assert context.identity.verified_at == previous_timestamp

    context.db.commit.assert_not_called()
