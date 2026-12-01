"""Tests for registered PostgreSQL connection verification."""

import hashlib
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.connectors.database.postgresql_connector import PostgreSQLConnector
from app.services import postgresql_connection_verification as verification_service

from app.services.postgresql_connection_verification import (
    verify_postgresql_connection,
)
from app.services.postgresql_tls_binding import PostgreSQLTLSBindingError


@pytest.fixture(autouse=True)
def approved_verification_settings(tmp_path):
    """Provide isolated approved settings and a temporary test CA file."""
    certificate = tmp_path / "trusted-ca.pem"
    certificate.write_text(
        "test certificate content",
        encoding="utf-8",
    )

    with patch(
        "app.services.postgresql_connection_verification.settings"
    ) as mock_settings:
        mock_settings.postgresql_verification_enabled = True
        mock_settings.postgresql_verification_allowed_destinations = (
            "database.internal:5432"
        )
        mock_settings.postgresql_verification_ssl_root_cert = str(certificate)
        mock_settings.postgresql_verification_allowed_ip_networks = (
            "10.20.30.0/24"
        )

        with patch(
            "app.services.postgresql_connection_verification."
            "resolve_approved_postgresql_ip",
            return_value="10.20.30.10",
        ):
            yield


def make_context():
    db = MagicMock()
    identity = MagicMock()
    identity.host = "database.internal"
    identity.port = 5432
    identity.database_name = "client_data"
    identity.connection_revision = 1
    identity.is_verified = False
    identity.verified_at = None
    identity.verified_ca_sha256 = None
    db.get.return_value = identity
    db.query.return_value.filter.return_value.execution_options.return_value.with_for_update.return_value.one_or_none.return_value = identity
    return db, identity


def observe_private_ca(tmp_path):
    """Check the trusted CA while the connector is using it."""
    original_ca = tmp_path / "trusted-ca.pem"
    observations = []

    def validate_connection(config, *, password=None, tls_binding):
        assert tls_binding.ca_path == str(original_ca)
        assert tls_binding.ca_sha256 == hashlib.sha256(
            original_ca.read_bytes()
        ).hexdigest()

        def connect(**options):
            private_ca = Path(options["sslrootcert"])

            assert private_ca.is_file()
            assert private_ca != original_ca
            assert private_ca.read_bytes() == b"test certificate content"
            assert private_ca.read_bytes() == original_ca.read_bytes()
            assert options["sslmode"] == "verify-full"
            assert options["gssencmode"] == "disable"
            assert "default_transaction_read_only=on" in options["options"]

            observations.append(private_ca)

            connection = MagicMock()
            cursor = connection.__enter__.return_value.cursor.return_value
            cursor.__enter__.return_value.fetchone.return_value = (1,)

            def close_connection(*args):
                assert private_ca.is_file()
                return False

            connection.__exit__.side_effect = close_connection
            return connection

        with patch(
            "app.connectors.database.postgresql_protected_connection.settings",
            verification_service.settings,
        ), patch(
            "app.connectors.database.postgresql_connector.psycopg.connect",
            side_effect=connect,
        ):
            PostgreSQLConnector().validate_connection(
                config,
                password=password,
                tls_binding=tls_binding,
            )

    return validate_connection, observations


def assert_private_ca_cleanup(tmp_path, observations):
    assert len(observations) == 1
    assert not observations[0].exists()
    assert (tmp_path / "trusted-ca.pem").read_bytes() == (
        b"test certificate content"
    )


def test_verification_requires_tls_hostname_validation(tmp_path):
    db, _ = make_context()
    observe, observations = observe_private_ca(tmp_path)

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        connector.return_value.validate_connection.side_effect = observe

        verify_postgresql_connection(
            db,
            data_source_id=uuid.uuid4(),
            username="readonly_user",
            password="runtime_secret",
        )

    connector.return_value.validate_connection.assert_called_once()

    args, kwargs = (
        connector.return_value.validate_connection.call_args
    )

    config = args[0]

    assert config.ssl_mode == "verify-full"
    assert config.host == "database.internal"
    assert config.port == 5432
    assert kwargs["tls_binding"].ca_path == str(tmp_path / "trusted-ca.pem")
    assert "ssl_root_cert" not in kwargs
    assert_private_ca_cleanup(tmp_path, observations)


def test_successful_verification_records_status():
    db, identity = make_context()

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        result = verify_postgresql_connection(
            db,
            data_source_id=uuid.uuid4(),
            username="readonly_user",
            password="runtime_secret",
        )

    connector.return_value.validate_connection.assert_called_once()
    assert identity.is_verified is True
    assert identity.verified_at is not None
    assert identity.verified_ca_sha256 == hashlib.sha256(
        b"test certificate content"
    ).hexdigest()
    assert identity.connection_revision == 1
    db.query.return_value.filter.return_value.execution_options.assert_called_once_with(
        populate_existing=True,
        autoflush=False,
    )
    db.commit.assert_called_once()
    db.refresh.assert_called_once_with(identity)
    assert result is identity


def test_failed_verification_does_not_commit():
    db, identity = make_context()

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        connector.return_value.validate_connection.side_effect = ConnectionError(
            "Unable to validate the PostgreSQL connection."
        )

        with pytest.raises(ConnectionError):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password="runtime_secret",
            )

    assert identity.is_verified is False
    assert identity.verified_at is None
    assert identity.verified_ca_sha256 is None
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_missing_identity_rejected_without_connection():
    db, _ = make_context()
    db.get.return_value = None

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        with pytest.raises(ValueError):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password=None,
            )

    connector.assert_not_called()
    db.commit.assert_not_called()



def test_destination_change_during_verification_is_rejected():
    db, original_identity = make_context()

    changed_identity = MagicMock()
    changed_identity.host = "different.internal"
    changed_identity.port = 5432
    changed_identity.database_name = "client_data"
    changed_identity.connection_revision = 2
    changed_identity.is_verified = False
    changed_identity.verified_at = None
    changed_identity.verified_ca_sha256 = None

    db.query.return_value.filter.return_value.execution_options.return_value.with_for_update.return_value.one_or_none.return_value = changed_identity

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        with pytest.raises(ValueError, match="changed during verification"):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password="runtime_secret",
            )

    connector.return_value.validate_connection.assert_called_once()
    assert changed_identity.is_verified is False
    assert changed_identity.verified_at is None
    assert changed_identity.verified_ca_sha256 is None
    db.query.return_value.filter.return_value.execution_options.assert_called_once_with(
        populate_existing=True,
        autoflush=False,
    )
    db.query.return_value.filter.return_value.execution_options.return_value.with_for_update.return_value.one_or_none.assert_called_once()
    db.commit.assert_not_called()
    assert db.rollback.call_count == 2



def test_revision_change_during_verification_is_rejected():
    db, original_identity = make_context()
    original_identity.connection_revision = 1

    changed_identity = MagicMock()
    changed_identity.host = original_identity.host
    changed_identity.port = original_identity.port
    changed_identity.database_name = original_identity.database_name
    changed_identity.connection_revision = 3
    changed_identity.is_verified = False
    changed_identity.verified_at = None
    changed_identity.verified_ca_sha256 = None

    db.query.return_value.filter.return_value.execution_options.return_value.with_for_update.return_value.one_or_none.return_value = changed_identity

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        with pytest.raises(ValueError, match="changed during verification"):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password="runtime_secret",
            )

    connector.return_value.validate_connection.assert_called_once()
    assert changed_identity.is_verified is False
    assert changed_identity.verified_at is None
    assert changed_identity.verified_ca_sha256 is None
    db.query.return_value.filter.return_value.execution_options.assert_called_once_with(
        populate_existing=True,
        autoflush=False,
    )
    db.query.return_value.filter.return_value.execution_options.return_value.with_for_update.return_value.one_or_none.assert_called_once()
    db.commit.assert_not_called()
    assert db.rollback.call_count == 2



def test_verification_disabled_blocks_connection():
    db, identity = make_context()

    with (
        patch(
            "app.services.postgresql_connection_verification.settings"
        ) as mock_settings,
        patch(
            "app.services.postgresql_connection_verification.PostgreSQLConnector"
        ) as connector,
    ):
        mock_settings.postgresql_verification_enabled = False

        with pytest.raises(ValueError, match="disabled"):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password="runtime_secret",
            )

    connector.assert_not_called()
    db.commit.assert_not_called()
    assert identity.is_verified is False


def test_unapproved_hostname_blocks_connection():
    db, identity = make_context()
    identity.host = "unapproved.internal"

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        with pytest.raises(ValueError, match="not approved"):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password="runtime_secret",
            )

    connector.assert_not_called()
    db.commit.assert_not_called()
    assert identity.is_verified is False


def test_unapproved_port_blocks_connection():
    db, identity = make_context()
    identity.port = 5433

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        with pytest.raises(ValueError, match="not approved"):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password="runtime_secret",
            )

    connector.assert_not_called()
    db.commit.assert_not_called()
    assert identity.is_verified is False



def test_missing_ca_file_blocks_connection(tmp_path):
    """A missing trusted CA file must prevent network access."""
    db, identity = make_context()
    missing_certificate = tmp_path / "missing-ca.pem"

    with (
        patch(
            "app.services.postgresql_connection_verification.settings"
        ) as mock_settings,
        patch(
            "app.services.postgresql_connection_verification.PostgreSQLConnector"
        ) as connector,
    ):
        mock_settings.postgresql_verification_enabled = True
        mock_settings.postgresql_verification_allowed_destinations = (
            "database.internal:5432"
        )
        mock_settings.postgresql_verification_ssl_root_cert = str(
            missing_certificate
        )

        with pytest.raises(
            PostgreSQLTLSBindingError,
            match="Trusted TLS certificate could not be read",
        ):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password="runtime_secret",
            )

    connector.assert_not_called()
    db.commit.assert_not_called()
    assert identity.is_verified is False
    assert identity.verified_at is None



def test_verification_pins_approved_destination_ip(tmp_path):
    """The connector must receive the authorized IP and original hostname."""
    db, _ = make_context()
    observe, observations = observe_private_ca(tmp_path)

    with patch(
        "app.services.postgresql_connection_verification.PostgreSQLConnector"
    ) as connector:
        connector.return_value.validate_connection.side_effect = observe

        verify_postgresql_connection(
            db,
            data_source_id=uuid.uuid4(),
            username="readonly_user",
            password="runtime_secret",
        )

    connector.return_value.validate_connection.assert_called_once()

    args, kwargs = connector.return_value.validate_connection.call_args
    config = args[0]

    assert config.host == "database.internal"
    assert config.host_address == "10.20.30.10"
    assert config.port == 5432
    assert config.ssl_mode == "verify-full"
    assert kwargs["tls_binding"].ca_path == str(tmp_path / "trusted-ca.pem")
    assert "ssl_root_cert" not in kwargs
    assert_private_ca_cleanup(tmp_path, observations)


def test_dns_authorization_failure_blocks_connection():
    """A rejected DNS destination must never reach the connector."""
    db, identity = make_context()

    with (
        patch(
            "app.services.postgresql_connection_verification."
            "resolve_approved_postgresql_ip",
            side_effect=ValueError(
                "PostgreSQL DNS returned an unauthorized destination IP."
            ),
        ),
        patch(
            "app.services.postgresql_connection_verification.PostgreSQLConnector"
        ) as connector,
    ):
        with pytest.raises(ValueError, match="unauthorized destination IP"):
            verify_postgresql_connection(
                db,
                data_source_id=uuid.uuid4(),
                username="readonly_user",
                password="runtime_secret",
            )

    connector.assert_not_called()
    db.commit.assert_not_called()
    assert identity.is_verified is False
    assert identity.verified_at is None
