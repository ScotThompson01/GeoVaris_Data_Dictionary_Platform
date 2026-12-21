"""Internal SQL Server registration verification.

The caller owns the transaction. Verification never commits and never
stores connection credentials. No API or runtime activation is provided.
"""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.sqlserver_connection_identity import (
    SQLServerConnectionIdentity,
)
from app.services.database_discovery_approval import (
    load_sqlserver_discovery_approval,
)
from app.services.project_authorization import (
    require_data_source_connection_manager,
)
from app.services.protected_sqlserver_discovery import (
    _read_session_identity,
)
from app.services.sqlserver_connection_registration import (
    normalize_destination,
)
from app.services.sqlserver_protected_connection import (
    capture_sqlserver_tls_binding,
    open_protected_sqlserver_connection,
)
from app.services.trusted_database_verification import (
    load_sqlserver_deployment_policy,
)


class SQLServerConnectionVerificationError(ValueError):
    """The registered SQL Server connection could not be verified."""


def _require(condition):
    if not condition:
        raise SQLServerConnectionVerificationError(
            "SQL Server connection verification failed."
        )


def _source(db, source_id):
    result = db.scalar(
        select(DataSource)
        .where(DataSource.id == source_id)
        .with_for_update()
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
    )

    _require(result is not None)
    _require(result.id == source_id)
    _require(result.is_active is True)
    _require(result.source_type == "sql_server")
    _require(result.connection_mode == "database")

    return result


def _registration(db, source_id, expected_revision):
    result = db.scalar(
        select(SQLServerConnectionIdentity)
        .where(
            SQLServerConnectionIdentity.data_source_id
            == source_id
        )
        .with_for_update()
        .execution_options(
            populate_existing=True,
            autoflush=False,
        )
    )

    _require(result is not None)
    _require(result.data_source_id == source_id)

    _require(
        type(result.connection_revision) is int
        and result.connection_revision == expected_revision
    )

    return result


def _destination(registration):
    destination = normalize_destination(
        registration.host,
        registration.port,
        registration.database_name,
    )

    _require(
        destination
        == (
            registration.host,
            registration.port,
            registration.database_name,
        )
    )

    return destination


def stage_sqlserver_connection_verification(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    expected_revision: int,
    username: str,
    password: SecretStr,
) -> SQLServerConnectionIdentity:
    """Verify a registered destination using pinned deployment evidence."""

    try:
        _require(type(user_id) is UUID)
        _require(type(data_source_id) is UUID)

        _require(
            type(expected_revision) is int
            and expected_revision > 0
        )

        _require(
            type(username) is str
            and 0 < len(username) <= 255
            and username == username.strip()
        )

        _require(
            isinstance(password, SecretStr)
            and bool(password.get_secret_value())
        )

        _require(db.get_bind().dialect.name == "postgresql")

        source = _source(db, data_source_id)
        project_id = source.project_id

        require_data_source_connection_manager(
            db,
            user_id=user_id,
            project_id=project_id,
        )

        registration = _registration(
            db, data_source_id, expected_revision
        )

        destination = _destination(registration)

        approval = load_sqlserver_discovery_approval(
            data_source_id=data_source_id
        )

        _require(
            type(approval.format_version) is int
            and approval.format_version == 2
        )

        _require(
            type(approval.technical_fields) is tuple
            and bool(approval.technical_fields)
        )

        identity = approval.identity

        _require(identity.project_id == project_id)
        _require(identity.data_source_id == data_source_id)
        _require(identity.source_type == "sql_server")
        _require(identity.principal == username)
        _require(identity.connection_revision == expected_revision)

        policy = load_sqlserver_deployment_policy()

        _require(policy.enabled is True)
        _require(policy.encryption_mode == "strict")

        binding = capture_sqlserver_tls_binding(policy)

        _require(
            binding.sha256 == identity.trust_fingerprint
        )

        with open_protected_sqlserver_connection(
            policy=policy,
            host=destination[0],
            port=destination[1],
            database=destination[2],
            username=username,
            password=password,
            verified_trust_sha256=identity.trust_fingerprint,
        ) as (connection, address):

            cursor = connection.cursor()

            try:
                observed = _read_session_identity(
                    cursor,
                    database_name=destination[2],
                    username=username,
                    address=address,
                    port=destination[1],
                )
            finally:
                cursor.close()

            _require(observed.database_name == destination[2])
            _require(observed.principal == username)
            _require(observed.original_login == username)
            _require(observed.server_identity == identity.server_identity)
            _require(
                observed.database_identity == identity.database_identity
            )
            _require(observed.server_port == destination[1])

        current_source = _source(db, data_source_id)

        _require(current_source.project_id == project_id)

        current_registration = _registration(
            db, data_source_id, expected_revision
        )

        _require(
            _destination(current_registration) == destination
        )

        current_approval = load_sqlserver_discovery_approval(
            data_source_id=data_source_id
        )

        _require(current_approval == approval)

        current_policy = load_sqlserver_deployment_policy()
        _require(current_policy == policy)

        current_binding = capture_sqlserver_tls_binding(
            current_policy
        )

        _require(current_binding == binding)

        require_data_source_connection_manager(
            db,
            user_id=user_id,
            project_id=project_id,
        )

        current_registration.is_verified = True
        current_registration.verified_at = datetime.now(timezone.utc)
        current_registration.verified_trust_sha256 = binding.sha256

        db.flush()

        return current_registration

    except (HTTPException, SQLServerConnectionVerificationError):
        db.rollback()
        raise

    except Exception:
        db.rollback()

        raise SQLServerConnectionVerificationError(
            "SQL Server connection verification failed."
        ) from None
