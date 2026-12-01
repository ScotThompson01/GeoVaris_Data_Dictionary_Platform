"""Shared PostgreSQL TLS authorization evidence validation.

This service compares current trusted CA configuration with
previously verified and authorized certificate fingerprints.

It does not establish database connections, authorize workloads,
modify database records, or own a database transaction.

Successful validation represents a point-in-time trust check.
Protected connectors must still materialize the bound CA bytes
immediately before establishing a source connection.
"""

from __future__ import annotations

import hmac
import re

from app.services.postgresql_tls_binding import (
    PostgreSQLTLSBinding,
    PostgreSQLTLSBindingError,
    capture_postgresql_tls_binding,
)


def _require_ca_fingerprint(value: object) -> str:
    """Require canonical SHA-256 fingerprint evidence."""

    if (
        type(value) is not str
        or re.fullmatch(r"[0-9a-f]{64}", value) is None
    ):
        raise PostgreSQLTLSBindingError(
            "Required PostgreSQL TLS fingerprint evidence is invalid."
        )

    return value


def _require_matching_fingerprints(
    observed: str,
    expected: str,
) -> None:
    """Compare validated fingerprints without exposing their values."""

    if not hmac.compare_digest(observed, expected):
        raise PostgreSQLTLSBindingError(
            "PostgreSQL TLS fingerprint evidence does not match."
        )


def capture_verified_postgresql_tls_binding(
    *,
    settings: object,
    verified_ca_sha256: object,
) -> PostgreSQLTLSBinding:
    """Capture current trust only when verified evidence matches.

    Missing legacy evidence is rejected rather than inferred.
    This operation does not independently verify connection identity,
    destination policy, account approval, or workload authorization.
    """

    verified_fingerprint = _require_ca_fingerprint(
        verified_ca_sha256
    )

    binding = capture_postgresql_tls_binding(
        settings=settings
    )

    _require_matching_fingerprints(
        binding.ca_sha256,
        verified_fingerprint,
    )

    return binding


def revalidate_postgresql_tls_snapshot(
    *,
    settings: object,
    verified_ca_sha256: object,
    expected_tls_binding: PostgreSQLTLSBinding,
) -> PostgreSQLTLSBinding:
    """Require current trust to match the original authorization.

    Both the configured path and the exact CA fingerprint must
    match the earlier immutable snapshot.

    Agreement between newly configured CA bytes and newly stored
    verification evidence cannot make an older snapshot valid.
    """

    if type(expected_tls_binding) is not PostgreSQLTLSBinding:
        raise PostgreSQLTLSBindingError(
            "Required PostgreSQL TLS snapshot is invalid."
        )

    expected_path = expected_tls_binding.ca_path

    if (
        type(expected_path) is not str
        or not expected_path.strip()
        or expected_path.strip().lower() == "system"
        or "\x00" in expected_path
    ):
        raise PostgreSQLTLSBindingError(
            "Required PostgreSQL TLS snapshot is invalid."
        )

    expected_fingerprint = _require_ca_fingerprint(
        expected_tls_binding.ca_sha256
    )

    verified_fingerprint = _require_ca_fingerprint(
        verified_ca_sha256
    )

    _require_matching_fingerprints(
        verified_fingerprint,
        expected_fingerprint,
    )

    current_binding = capture_verified_postgresql_tls_binding(
        settings=settings,
        verified_ca_sha256=verified_fingerprint,
    )

    if current_binding.ca_path != expected_path:
        raise PostgreSQLTLSBindingError(
            "PostgreSQL TLS snapshot configuration has changed."
        )

    return current_binding


def revalidate_postgresql_tls_evidence(
    *,
    settings: object,
    verified_ca_sha256: object,
    authorized_ca_sha256: object,
) -> PostgreSQLTLSBinding:
    """Compare current trust with persisted authorization evidence.

    Persisted authorization evidence contains a fingerprint,
    not the original configured certificate path.

    This operation is for current transaction consistency checks.
    It is not a historical evidence verifier or permission to
    establish a source connection.
    """

    authorized_fingerprint = _require_ca_fingerprint(
        authorized_ca_sha256
    )

    verified_fingerprint = _require_ca_fingerprint(
        verified_ca_sha256
    )

    _require_matching_fingerprints(
        verified_fingerprint,
        authorized_fingerprint,
    )

    return capture_verified_postgresql_tls_binding(
        settings=settings,
        verified_ca_sha256=verified_fingerprint,
    )
