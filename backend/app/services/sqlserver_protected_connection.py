"""Internal SQL Server protected TLS connection boundary.

Deployment policy must originate from trusted server configuration.
Never construct policy from an untrusted discovery request.

This module does not authorize users, verify registrations,
establish metadata completeness or activate historical snapshots.
"""

import hashlib
import ipaddress
import os
import re
import socket
import ssl
import stat
import tempfile

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import pyodbc

from pydantic import SecretStr


class SQLServerProtectedConnectionError(ValueError):
    """Sanitized protected connection failure."""


@dataclass(frozen=True)
class SQLServerDeploymentPolicy:
    enabled: bool
    allowed_destinations: str = field(repr=False)
    allowed_ip_networks: str = field(repr=False)
    certificate_path: Path = field(repr=False)
    encryption_mode: str = "strict"


@dataclass(frozen=True)
class SQLServerTLSBinding:
    sha256: str
    certificate: bytes = field(repr=False)


def _require(condition: bool) -> None:
    if not condition:
        raise SQLServerProtectedConnectionError(
            "SQL Server protected connection requirements not met."
        )


def _valid_host(host: str) -> bool:
    return (
        type(host) is str
        and 1 <= len(host) <= 253
        and all(
            re.fullmatch(
                r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?",
                label,
            )
            is not None
            for label in host.split(".")
        )
    )


def _valid_text(value: str, maximum: int) -> bool:
    return (
        type(value) is str
        and 1 <= len(value) <= maximum
        and value == value.strip()
        and all(
            ord(character) >= 32
            and ord(character) != 127
            for character in value
        )
    )


def parse_destinations(value: str) -> frozenset:
    _require(type(value) is str and bool(value.strip()))

    destinations = set()

    for item in value.split(","):
        item = item.strip()

        _require(item.count(":") == 1)

        host, port_text = item.split(":", 1)

        _require(_valid_host(host))

        _require(
            re.fullmatch(r"[0-9]{1,5}", port_text)
            is not None
        )

        port = int(port_text)

        _require(1 <= port <= 65535)

        destinations.add((host.lower(), port))

    return frozenset(destinations)


def parse_networks(value: str) -> tuple:
    _require(type(value) is str and bool(value.strip()))

    networks = []

    for item in value.split(","):
        item = item.strip()

        _require("/" in item)

        try:
            networks.append(
                ipaddress.ip_network(item, strict=True)
            )

        except ValueError:
            raise SQLServerProtectedConnectionError(
                "Invalid SQL Server network policy."
            ) from None

    return tuple(networks)


def resolve_approved_sqlserver_ip(
    policy: SQLServerDeploymentPolicy,
    host: str,
    port: int,
) -> str:
    """Require every resolved address to satisfy deployment policy."""

    _require(type(policy) is SQLServerDeploymentPolicy)
    _require(policy.enabled is True)
    _require(_valid_host(host))
    _require(type(port) is int and 1 <= port <= 65535)

    _require(
        (host.lower(), port)
        in parse_destinations(policy.allowed_destinations)
    )

    networks = parse_networks(
        policy.allowed_ip_networks
    )

    try:
        results = socket.getaddrinfo(
            host,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )

        addresses = {
            ipaddress.ip_address(result[4][0])
            for result in results
        }

    except (OSError, ValueError, IndexError, TypeError):
        raise SQLServerProtectedConnectionError(
            "SQL Server destination resolution failed."
        ) from None

    _require(bool(addresses))

    for address in addresses:
        _require(
            not address.is_unspecified
            and not address.is_multicast
            and getattr(address, "scope_id", None) is None
            and any(
                address in network
                for network in networks
            )
        )

    return str(
        sorted(
            addresses,
            key=lambda address: (
                address.version,
                int(address),
            ),
        )[0]
    )


def capture_sqlserver_tls_binding(
    policy: SQLServerDeploymentPolicy,
) -> SQLServerTLSBinding:
    """Capture one bounded, regular PEM certificate.

    The deployment certificate directory must be controlled
    by the platform administrator.
    """

    _require(type(policy) is SQLServerDeploymentPolicy)
    _require(policy.enabled is True)

    path = policy.certificate_path

    _require(isinstance(path, Path))
    _require(path.is_absolute())

    # This protected implementation requires Linux/POSIX
    # filesystem semantics, including no-follow opens.
    _require(hasattr(os, "O_NOFOLLOW"))

    descriptor = None

    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK,
        )

        before = os.fstat(descriptor)

        _require(stat.S_ISREG(before.st_mode))
        _require(1 <= before.st_size <= 65536)

        with os.fdopen(descriptor, "rb") as certificate:
            descriptor = None

            content = certificate.read(65537)

            after = os.fstat(
                certificate.fileno()
            )

        _require(len(content) == before.st_size)

        _require(
            (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            ==
            (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            )
        )

        pem = content.decode("ascii").strip()

        _require(
            pem.count("-----BEGIN CERTIFICATE-----") == 1
            and pem.count("-----END CERTIFICATE-----") == 1
            and pem.startswith("-----BEGIN CERTIFICATE-----")
            and pem.endswith("-----END CERTIFICATE-----")
        )

        der = ssl.PEM_cert_to_DER_cert(pem)

        _require(bool(der))

        _require(
            policy.encryption_mode in ("strict", "mandatory")
        )

        fingerprint_content = (
            content
            if policy.encryption_mode == "strict"
            else b"geovaris-sqlserver-mandatory-v1\x00" + content
        )

        return SQLServerTLSBinding(
            sha256=hashlib.sha256(
                fingerprint_content
            ).hexdigest(),
            certificate=content,
        )

    except SQLServerProtectedConnectionError:
        raise

    except Exception:
        raise SQLServerProtectedConnectionError(
            "SQL Server certificate capture failed."
        ) from None

    finally:
        if descriptor is not None:
            os.close(descriptor)


def _require_mandatory_trust_store(
    binding: SQLServerTLSBinding,
) -> None:
    """Preflight the administrator-managed OS trust store.

    This is not per-connection CA pinning. The ODBC driver
    performs certificate and hostname validation using its
    effective system trust configuration.

    Production mandatory-mode workers must use an approved,
    controlled trust store and undergo deployment validation.
    """

    try:
        expected = ssl.PEM_cert_to_DER_cert(
            binding.certificate.decode("ascii").strip()
        )

        context = ssl.create_default_context()

        trusted = context.get_ca_certs(
            binary_form=True
        )

        _require(expected in trusted)

    except SQLServerProtectedConnectionError:
        raise

    except Exception:
        raise SQLServerProtectedConnectionError(
            "SQL Server trust store validation failed."
        ) from None


def _odbc_value(value: str) -> str:
    return "{" + value.replace("}", "}}") + "}"


def _connection_string(
    *,
    address: str,
    port: int,
    database: str,
    username: str,
    password: SecretStr,
    certificate_path: Path,
    encryption_mode: str = "strict",
    expected_hostname: str | None = None,
) -> str:
    _require(
        type(encryption_mode) is str
        and encryption_mode in ("strict", "mandatory")
    )

    ip = ipaddress.ip_address(address)

    _require(
        not ip.is_unspecified
        and not ip.is_multicast
        and getattr(ip, "scope_id", None) is None
    )

    _require(type(port) is int and 1 <= port <= 65535)
    _require(_valid_text(database, 128))
    _require(_valid_text(username, 128))

    _require(type(password) is SecretStr)

    secret = password.get_secret_value()

    _require(
        1 <= len(secret) <= 4096
        and all(
            ord(character) >= 32
            and ord(character) != 127
            for character in secret
        )
    )

    endpoint = (
        f"tcp:[{ip}],{port}"
        if ip.version == 6
        else f"tcp:{ip},{port}"
    )

    values = {
        "DRIVER": "ODBC Driver 18 for SQL Server",
        "SERVER": endpoint,
        "DATABASE": database,
        "UID": username,
        "PWD": secret,
    }

    if encryption_mode == "strict":
        values["ServerCertificate"] = str(
            certificate_path
        )

        encryption_options = [
            "Encrypt=Strict",
        ]

    else:
        _require(_valid_host(expected_hostname))

        values["HostNameInCertificate"] = (
            expected_hostname.lower()
        )

        encryption_options = [
            "Encrypt=Mandatory",
            "TrustServerCertificate=No",
        ]

    return ";".join(
        [
            f"{key}={_odbc_value(value)}"
            for key, value in values.items()
        ]
        + encryption_options
        + [
            "ApplicationIntent=ReadOnly",
            "ConnectRetryCount=0",
            "MultiSubnetFailover=No",
        ]
    )


@contextmanager
def open_protected_sqlserver_connection(
    *,
    policy: SQLServerDeploymentPolicy,
    host: str,
    port: int,
    database: str,
    username: str,
    password: SecretStr,
    verified_trust_sha256: str,
    connect_timeout_seconds: int = 10,
    query_timeout_seconds: int = 30,
) -> Iterator:
    """Open a pinned TLS session and close it on every exit.

    This is an internal transport primitive, not an authorization
    decision. The caller must validate the registered source and
    session identity before discovering metadata.
    """

    connection = None

    try:
        _require(
            type(connect_timeout_seconds) is int
            and 1 <= connect_timeout_seconds <= 60
        )

        _require(
            type(query_timeout_seconds) is int
            and 1 <= query_timeout_seconds <= 300
        )

        _require(
            type(verified_trust_sha256) is str
            and re.fullmatch(
                r"[0-9a-f]{64}",
                verified_trust_sha256,
            ) is not None
        )

        _require(type(policy) is SQLServerDeploymentPolicy)
        _require(policy.enabled is True)

        _require(
            type(policy.encryption_mode) is str
            and policy.encryption_mode in (
                "strict",
                "mandatory",
            )
        )

        binding = capture_sqlserver_tls_binding(
            policy
        )

        _require(
            binding.sha256 == verified_trust_sha256
        )

        if policy.encryption_mode == "mandatory":
            _require_mandatory_trust_store(binding)

        address = resolve_approved_sqlserver_ip(
            policy,
            host,
            port,
        )

        with tempfile.TemporaryDirectory(
            prefix="geovaris-sqlserver-tls-"
        ) as directory:

            certificate_path = (
                Path(directory) / "server.pem"
            )

            with certificate_path.open("xb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(binding.certificate)

            # Disable ODBC connection pooling before opening
            # protected connections. The deployment must also
            # disable pooling before its first ODBC connection.
            pyodbc.pooling = False

            connection = pyodbc.connect(
                _connection_string(
                    address=address,
                    port=port,
                    database=database,
                    username=username,
                    password=password,
                    certificate_path=certificate_path,
                    encryption_mode=policy.encryption_mode,
                    expected_hostname=host,
                ),
                timeout=connect_timeout_seconds,
                autocommit=False,
            )

            try:
                connection.timeout = query_timeout_seconds

                yield connection, address

                _require(
                    capture_sqlserver_tls_binding(policy)
                    == binding
                )

                if policy.encryption_mode == "mandatory":
                    _require_mandatory_trust_store(binding)

                _require(
                    resolve_approved_sqlserver_ip(
                        policy,
                        host,
                        port,
                    ) == address
                )

            finally:
                try:
                    connection.rollback()
                finally:
                    connection.close()
                    connection = None

    except SQLServerProtectedConnectionError:
        raise

    except Exception:
        raise SQLServerProtectedConnectionError(
            "Protected SQL Server connection failed."
        ) from None
