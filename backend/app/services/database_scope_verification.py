"""Database discovery scope identity foundation.

All evidence must originate from trusted server-side registration
and protected source-session verification.

These data structures are not authorization tokens. This module
does not connect to databases or activate historical persistence.
"""

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from ipaddress import ip_address
import json
import re
from uuid import UUID

from app.models.data_source import DataSource
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)


class DatabaseScopeVerificationError(ValueError):
    """A trusted database scope could not be established."""


@dataclass(frozen=True)
class RegisteredDatabaseScope:
    project_id: UUID
    data_source_id: UUID
    source_type: str
    connection_revision: int
    host: str = field(repr=False)
    port: int
    database_name: str = field(repr=False)
    trust_fingerprint: str = field(repr=False)


@dataclass(frozen=True)
class DatabaseSessionScopeEvidence:
    source_type: str
    host: str = field(repr=False)
    port: int
    database_name: str = field(repr=False)
    principal: str = field(repr=False)
    server_identity: str = field(repr=False)
    database_identity: str = field(repr=False)
    server_ip: str = field(repr=False)
    trust_fingerprint: str = field(repr=False)
    approved_ip: str = field(repr=False)
    visibility_policy_id: str = field(repr=False)
    visibility_policy_revision: int
    connection_revision: int
    data_source_id: UUID


@dataclass(frozen=True)
class VerifiedDatabaseScope:
    scope_id: str
    source_type: str
    connection_revision: int


def _valid_text(value, maximum=255):
    return (
        type(value) is str
        and 0 < len(value) <= maximum
        and value == value.strip()
        and all(ord(c) >= 32 and ord(c) != 127 for c in value)
    )


def _positive_int(value):
    return type(value) is int and value > 0


def _valid_port(value):
    return type(value) is int and 1 <= value <= 65535


def _fingerprint(value):
    return (
        type(value) is str
        and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    )


def _valid_registration(registration):
    return (
        isinstance(registration, RegisteredDatabaseScope)
        and isinstance(registration.project_id, UUID)
        and isinstance(registration.data_source_id, UUID)
        and registration.source_type in {
            "postgresql", "sql_server"
        }
        and _positive_int(registration.connection_revision)
        and _valid_text(registration.host)
        and _valid_port(registration.port)
        and _valid_text(registration.database_name)
        and _fingerprint(registration.trust_fingerprint)
    )


def build_postgresql_registered_scope(
    source: DataSource,
    identity: PostgreSQLConnectionIdentity,
) -> RegisteredDatabaseScope:
    """Adapt an existing trusted PostgreSQL registration.

    The caller must authorize the source and load current records.
    Current deployment TLS and destination policy checks remain
    mandatory before any protected source connection.
    """

    try:
        if (
            not isinstance(source, DataSource)
            or not isinstance(
                identity, PostgreSQLConnectionIdentity
            )
            or source.source_type != "postgresql"
            or source.connection_mode != "database"
            or source.is_active is not True
            or source.id != identity.data_source_id
            or identity.is_verified is not True
            or not isinstance(identity.verified_at, datetime)
            or identity.verified_at.utcoffset() is None
        ):
            raise ValueError

        registration = RegisteredDatabaseScope(
            project_id=source.project_id,
            data_source_id=source.id,
            source_type=source.source_type,
            connection_revision=identity.connection_revision,
            host=identity.host,
            port=identity.port,
            database_name=identity.database_name,
            trust_fingerprint=identity.verified_ca_sha256,
        )

        if not _valid_registration(registration):
            raise ValueError

        return registration

    except Exception:
        raise DatabaseScopeVerificationError(
            "Trusted PostgreSQL registration is unavailable."
        ) from None


def build_database_scope(
    registration: RegisteredDatabaseScope,
    evidence: DatabaseSessionScopeEvidence,
) -> VerifiedDatabaseScope:
    """Derive identity from matching trusted registration and evidence.

    The caller must establish session authenticity, read-only access,
    metadata completeness, visibility-policy validity and transactional
    registration consistency independently.

    Never construct evidence from browser or request payloads.
    """

    try:
        if not _valid_registration(registration):
            raise ValueError

        if not isinstance(
            evidence, DatabaseSessionScopeEvidence
        ):
            raise ValueError

        if (
            not isinstance(evidence.data_source_id, UUID)
            or evidence.data_source_id
            != registration.data_source_id
            or not _positive_int(evidence.connection_revision)
            or evidence.connection_revision
            != registration.connection_revision
            or evidence.source_type != registration.source_type
            or evidence.host != registration.host
            or not _valid_port(evidence.port)
            or evidence.port != registration.port
            or evidence.database_name
            != registration.database_name
            or evidence.trust_fingerprint
            != registration.trust_fingerprint
            or not _valid_text(evidence.principal)
            or not _valid_text(evidence.server_identity)
            or not _valid_text(evidence.database_identity)
            or not _valid_text(evidence.visibility_policy_id)
            or not _positive_int(
                evidence.visibility_policy_revision
            )
            or type(evidence.server_ip) is not str
            or type(evidence.approved_ip) is not str
            or ip_address(evidence.server_ip)
            != ip_address(evidence.approved_ip)
        ):
            raise ValueError

        payload = {
            "version": 1,
            "project_id": str(registration.project_id),
            "data_source_id": str(registration.data_source_id),
            "source_type": registration.source_type,
            "connection_revision": (
                registration.connection_revision
            ),
            "host": registration.host,
            "port": registration.port,
            "database_name": registration.database_name,
            "trust_fingerprint": registration.trust_fingerprint,
            "principal": evidence.principal,
            "server_identity": evidence.server_identity,
            "database_identity": evidence.database_identity,
            "visibility_policy_id": (
                evidence.visibility_policy_id
            ),
            "visibility_policy_revision": (
                evidence.visibility_policy_revision
            ),
        }

        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

        return VerifiedDatabaseScope(
            scope_id="database:v1:" + sha256(encoded).hexdigest(),
            source_type=registration.source_type,
            connection_revision=registration.connection_revision,
        )

    except Exception:
        raise DatabaseScopeVerificationError(
            "Trusted database scope could not be established."
        ) from None
