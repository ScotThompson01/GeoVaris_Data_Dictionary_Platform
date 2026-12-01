"""Trusted PostgreSQL TLS certificate configuration binding.

Capture and revalidate configured CA certificate bytes without
establishing database connections or persisting raw certificate data.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import stat
import tempfile

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


MAX_CA_BUNDLE_BYTES = 4 * 1024 * 1024


class PostgreSQLTLSBindingError(RuntimeError):
    """Trusted TLS configuration could not be established."""


@dataclass(frozen=True, slots=True)
class PostgreSQLTLSBinding:
    """Immutable identity of a configured CA certificate."""

    ca_path: str
    ca_sha256: str


def _configured_ca_path(settings: object) -> str:
    """Validate the configured certificate path."""

    value = getattr(
        settings,
        "postgresql_verification_ssl_root_cert",
        None,
    )

    if (
        not isinstance(value, str)
        or not value.strip()
        or value.strip().lower() == "system"
        or "\x00" in value
    ):
        raise PostgreSQLTLSBindingError(
            "Trusted TLS certificate configuration is invalid."
        )

    return value


def _read_ca_bytes(path: str) -> bytes:
    """Read bounded certificate bytes from a regular file."""

    if os.name != "posix":
        raise PostgreSQLTLSBindingError(
            "Trusted TLS file security is unsupported "
            "on this runtime."
        )

    try:
        initial = os.stat(path)

        if not stat.S_ISREG(initial.st_mode):
            raise PostgreSQLTLSBindingError(
                "Trusted TLS certificate is not a regular file."
            )

        flags = os.O_RDONLY | os.O_NONBLOCK
        flags |= getattr(os, "O_CLOEXEC", 0)

        descriptor = os.open(path, flags)

        try:
            before = os.fstat(descriptor)

            if not stat.S_ISREG(before.st_mode):
                raise PostgreSQLTLSBindingError(
                    "Trusted TLS certificate is not a regular file."
                )

            if (
                initial.st_dev != before.st_dev
                or initial.st_ino != before.st_ino
            ):
                raise PostgreSQLTLSBindingError(
                    "Trusted TLS certificate changed during access."
                )

            if not 0 < before.st_size <= MAX_CA_BUNDLE_BYTES:
                raise PostgreSQLTLSBindingError(
                    "Trusted TLS certificate size is invalid."
                )

            chunks: list[bytes] = []
            remaining = MAX_CA_BUNDLE_BYTES + 1

            while remaining:
                chunk = os.read(
                    descriptor,
                    min(remaining, 65536),
                )

                if not chunk:
                    break

                chunks.append(chunk)
                remaining -= len(chunk)

            content = b"".join(chunks)
            after = os.fstat(descriptor)

            if not 0 < len(content) <= MAX_CA_BUNDLE_BYTES:
                raise PostgreSQLTLSBindingError(
                    "Trusted TLS certificate size is invalid."
                )

            if (
                before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns
                or len(content) != after.st_size
            ):
                raise PostgreSQLTLSBindingError(
                    "Trusted TLS certificate changed during access."
                )

            return content

        finally:
            os.close(descriptor)

    except (OSError, ValueError, OverflowError):
        raise PostgreSQLTLSBindingError(
            "Trusted TLS certificate could not be read."
        ) from None


def capture_postgresql_tls_binding(
    *,
    settings: object,
) -> PostgreSQLTLSBinding:
    """Capture the configured path and exact CA byte fingerprint."""

    path = _configured_ca_path(settings)
    content = _read_ca_bytes(path)

    return PostgreSQLTLSBinding(
        ca_path=path,
        ca_sha256=hashlib.sha256(content).hexdigest(),
    )


def _validate_binding(
    binding: PostgreSQLTLSBinding,
) -> None:
    """Reject malformed or unsupported binding values."""

    if not isinstance(binding, PostgreSQLTLSBinding):
        raise PostgreSQLTLSBindingError(
            "Trusted TLS binding is invalid."
        )

    if (
        not isinstance(binding.ca_path, str)
        or not binding.ca_path.strip()
        or not isinstance(binding.ca_sha256, str)
        or re.fullmatch(
            r"[0-9a-f]{64}",
            binding.ca_sha256,
        ) is None
    ):
        raise PostgreSQLTLSBindingError(
            "Trusted TLS binding is invalid."
        )


@contextmanager
def materialize_postgresql_tls_binding(
    *,
    settings: object,
    binding: PostgreSQLTLSBinding,
) -> Iterator[str]:
    """Yield a private CA copy matching the captured binding."""

    _validate_binding(binding)

    configured_path = _configured_ca_path(settings)

    if configured_path != binding.ca_path:
        raise PostgreSQLTLSBindingError(
            "Trusted TLS certificate configuration changed."
        )

    content = _read_ca_bytes(configured_path)
    observed_digest = hashlib.sha256(content).hexdigest()

    if not hmac.compare_digest(
        observed_digest,
        binding.ca_sha256,
    ):
        raise PostgreSQLTLSBindingError(
            "Trusted TLS certificate fingerprint mismatch."
        )

    try:
        directory = tempfile.TemporaryDirectory(
            prefix="geovaris-tls-",
        )
    except OSError:
        raise PostgreSQLTLSBindingError(
            "Private TLS directory could not be created."
        ) from None

    try:
        try:
            os.chmod(directory.name, 0o700)

            directory_mode = stat.S_IMODE(
                os.stat(directory.name).st_mode
            )

            if directory_mode & 0o077:
                raise PostgreSQLTLSBindingError(
                    "Private TLS directory permissions are invalid."
                )

            certificate = Path(directory.name) / "ca.pem"

            descriptor = os.open(
                certificate,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )

            try:
                os.fchmod(descriptor, 0o600)

                file_mode = stat.S_IMODE(
                    os.fstat(descriptor).st_mode
                )

                if file_mode & 0o077:
                    raise PostgreSQLTLSBindingError(
                        "Private TLS file permissions are invalid."
                    )

                remaining = memoryview(content)

                while remaining:
                    written = os.write(
                        descriptor,
                        remaining,
                    )

                    if written <= 0:
                        raise PostgreSQLTLSBindingError(
                            "Private TLS certificate write failed."
                        )

                    remaining = remaining[written:]

            finally:
                os.close(descriptor)

        except OSError:
            raise PostgreSQLTLSBindingError(
                "Private TLS certificate could not be created."
            ) from None

        yield str(certificate)

    finally:
        try:
            directory.cleanup()
        except OSError:
            raise PostgreSQLTLSBindingError(
                "Private TLS certificate cleanup failed."
            ) from None
