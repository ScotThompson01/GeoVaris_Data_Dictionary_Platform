"""Deployment-controlled database discovery approvals.

The administrator provisions the manifest and its expected SHA256
independently of source discovery.

The application process environment and manifest directory must be
protected against modification by request users and source accounts.

No credentials, source records, HTTP request models or history
activation are supported here.
"""

from dataclasses import dataclass, field

from app.services.technical_metadata_approval import (
    ApprovedTechnicalField,
    _validate as _validate_technical_field,
)
from hashlib import sha256
from pathlib import Path
from uuid import UUID
import hmac
import json
import os
import re
import stat

from app.services.trusted_database_verification import (
    ApprovedDatabaseIdentity,
    ApprovedMetadataInventory,
    InventoryField,
    InventoryObject,
    MAX_OBJECTS,
    MAX_FIELDS,
    _inventory_map,
)


MAX_MANIFEST_BYTES = 32 * 1024 * 1024

PATH_ENV = "GEOVARIS_POSTGRESQL_DISCOVERY_APPROVAL_PATH"
HASH_ENV = "GEOVARIS_POSTGRESQL_DISCOVERY_APPROVAL_SHA256"


class DiscoveryApprovalError(ValueError):
    """Sanitized deployment approval failure."""


def _require(condition: bool) -> None:
    if not condition:
        raise DiscoveryApprovalError(
            "Trusted discovery approval unavailable or invalid."
        )


def _text(value):
    _require(
        type(value) is str
        and 0 < len(value) <= 255
        and value == value.strip()
        and all(ord(c) >= 32 and ord(c) != 127 for c in value)
    )
    return value


def _positive(value):
    _require(type(value) is int and value > 0)
    return value


def _uuid(value):
    _require(type(value) is str)
    result = UUID(value)
    _require(str(result) == value)
    return result


def _keys(value, expected):
    _require(type(value) is dict)
    _require(set(value) == set(expected))


def _unique_pairs(pairs):
    result = {}

    for key, value in pairs:
        _require(key not in result)
        result[key] = value

    return result


@dataclass(frozen=True)
class DatabaseDiscoveryApproval:
    identity: ApprovedDatabaseIdentity = field(repr=False)
    inventory: ApprovedMetadataInventory = field(repr=False)
    manifest_sha256: str = field(repr=False)
    format_version: int = 1
    technical_fields: tuple[
        tuple[str, str, ApprovedTechnicalField], ...
    ] = field(default=(), repr=False)


def _read_manifest(path, expected_hash):
    _require(type(path) is str and bool(path))
    _require(Path(path).is_absolute())

    _require(
        type(expected_hash) is str
        and re.fullmatch(r"[0-9a-f]{64}", expected_hash)
        is not None
    )

    # This initial implementation targets the Linux backend
    # container. Fail closed when no-follow support is absent.

    _require(hasattr(os, "O_NOFOLLOW"))
    _require(hasattr(os, "O_NONBLOCK"))

    descriptor = os.open(
        path,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
    )

    try:
        before = os.fstat(descriptor)

        _require(stat.S_ISREG(before.st_mode))
        _require(before.st_nlink == 1)
        _require(0 < before.st_size <= MAX_MANIFEST_BYTES)

        with os.fdopen(os.dup(descriptor), "rb") as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)

        after = os.fstat(descriptor)

        _require(
            before.st_dev == after.st_dev
            and before.st_ino == after.st_ino
            and before.st_size == after.st_size == len(raw)
            and before.st_mtime_ns == after.st_mtime_ns
            and before.st_ctime_ns == after.st_ctime_ns
        )

        _require(len(raw) <= MAX_MANIFEST_BYTES)

        digest = sha256(raw).hexdigest()

        _require(hmac.compare_digest(digest, expected_hash))

        return raw, digest

    finally:
        os.close(descriptor)


def load_database_discovery_approval(
    *,
    data_source_id: UUID,
) -> DatabaseDiscoveryApproval:
    """Load the independently pinned PostgreSQL approval."""
    return _load_approval(data_source_id, "postgresql")


def load_sqlserver_discovery_approval(
    *,
    data_source_id: UUID,
) -> DatabaseDiscoveryApproval:
    """Load the independently pinned SQL Server approval."""
    return _load_approval(data_source_id, "sql_server")


def _load_approval(
    data_source_id: UUID,
    engine: str,
) -> DatabaseDiscoveryApproval:
    """Read and validate a deployment-controlled approval.

    Public entry points select the expected engine. A manifest
    cannot select its own engine, path or expected digest.
    """
    if engine == "postgresql":
        path_env, hash_env = PATH_ENV, HASH_ENV
    elif engine == "sql_server":
        path_env = "GEOVARIS_SQLSERVER_DISCOVERY_APPROVAL_PATH"
        hash_env = "GEOVARIS_SQLSERVER_DISCOVERY_APPROVAL_SHA256"
    else:
        raise DiscoveryApprovalError(
            "Unsupported database engine."
        )

    try:
        _require(type(data_source_id) is UUID)

        raw, digest = _read_manifest(
            os.environ.get(path_env, ""),
            os.environ.get(hash_env, ""),
        )

        document = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
        )

        _keys(
            document,
            {
                "format_version",
                "identity",
                "inventory",
            },
        )

        version = document["format_version"]

        _require(
            type(version) is int
            and (
                version == 1
                or (version == 2 and engine in ("sql_server", "postgresql"))
            )
        )

        identity = document["identity"]

        _keys(
            identity,
            {
                "project_id",
                "data_source_id",
                "source_type",
                "connection_revision",
                "principal",
                "server_identity",
                "database_identity",
                "trust_fingerprint",
                "visibility_policy_id",
                "visibility_policy_revision",
            },
        )

        _require(identity["source_type"] == engine)

        _require(
            _uuid(identity["data_source_id"])
            == data_source_id
        )

        fingerprint = identity["trust_fingerprint"]

        _require(
            type(fingerprint) is str
            and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            is not None
        )

        approved = ApprovedDatabaseIdentity(
            project_id=_uuid(identity["project_id"]),
            data_source_id=data_source_id,
            source_type=engine,
            connection_revision=_positive(
                identity["connection_revision"]
            ),
            principal=_text(identity["principal"]),
            server_identity=_text(identity["server_identity"]),
            database_identity=_text(identity["database_identity"]),
            trust_fingerprint=fingerprint,
            visibility_policy_id=_text(
                identity["visibility_policy_id"]
            ),
            visibility_policy_revision=_positive(
                identity["visibility_policy_revision"]
            ),
        )

        inventory = document["inventory"]

        _keys(
            inventory,
            {
                "inventory_revision",
                "schemas",
                "objects",
            },
        )

        schemas = inventory["schemas"]

        _require(type(schemas) is list)
        _require(0 < len(schemas) <= MAX_OBJECTS)

        schemas = tuple(_text(value) for value in schemas)

        _require(len(set(schemas)) == len(schemas))

        objects = inventory["objects"]

        _require(type(objects) is list)
        _require(0 < len(objects) <= MAX_OBJECTS)

        parsed = []
        technical_fields = []
        total_fields = 0

        for obj in objects:
            _keys(
                obj,
                {
                    "schema",
                    "name",
                    "object_type",
                    "fields",
                },
            )

            _require(type(obj["fields"]) is list)

            total_fields += len(obj["fields"])

            _require(total_fields <= MAX_FIELDS)

            fields = []

            for item in obj["fields"]:
                if version == 1:
                    _keys(item, {"name", "ordinal"})
                else:
                    _keys(
                        item,
                        {
                            "name",
                            "ordinal",
                            "native_data_type",
                            "max_length",
                            "numeric_precision",
                            "numeric_scale",
                            "is_nullable",
                            "is_primary_key",
                            "is_unique",
                        },
                    )

                    technical = ApprovedTechnicalField(
                        name=_text(item["name"]),
                        ordinal=_positive(item["ordinal"]),
                        native_data_type=_text(
                            item["native_data_type"]
                        ),
                        max_length=item["max_length"],
                        numeric_precision=item["numeric_precision"],
                        numeric_scale=item["numeric_scale"],
                        is_nullable=item["is_nullable"],
                        is_primary_key=item["is_primary_key"],
                        is_unique=item["is_unique"],
                    )

                    _validate_technical_field(technical, engine)

                    technical_fields.append(
                        (
                            _text(obj["schema"]),
                            _text(obj["name"]),
                            technical,
                        )
                    )

                fields.append(
                    InventoryField(
                        name=_text(item["name"]),
                        ordinal=_positive(item["ordinal"]),
                    )
                )

            parsed.append(
                InventoryObject(
                    schema=_text(obj["schema"]),
                    name=_text(obj["name"]),
                    object_type=_text(obj["object_type"]),
                    fields=tuple(fields),
                )
            )

        parsed = tuple(parsed)

        _inventory_map(
            parsed,
            frozenset(schemas),
            engine,
        )

        return DatabaseDiscoveryApproval(
            identity=approved,
            inventory=ApprovedMetadataInventory(
                data_source_id=data_source_id,
                connection_revision=approved.connection_revision,
                visibility_policy_id=approved.visibility_policy_id,
                visibility_policy_revision=(
                    approved.visibility_policy_revision
                ),
                inventory_revision=_positive(
                    inventory["inventory_revision"]
                ),
                schemas=schemas,
                objects=parsed,
            ),
            manifest_sha256=digest,
            format_version=version,
            technical_fields=tuple(technical_fields),
        )

    except DiscoveryApprovalError:
        raise

    except Exception:
        raise DiscoveryApprovalError(
            "Trusted discovery approval unavailable or invalid."
        ) from None
