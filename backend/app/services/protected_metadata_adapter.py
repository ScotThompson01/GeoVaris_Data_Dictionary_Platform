"""Normalize protected database observations for later persistence.

This module does not authorize users, prove schema visibility,
execute source queries, persist metadata, or activate history.

Inventory evidence and normalized metadata originate from the
same protected observation. No second source connection is used.
"""

from dataclasses import dataclass, field, replace

from app.connectors.base import (
    DiscoveredField,
    DiscoveredObject,
)
from app.connectors.database.sqlserver_connector import (
    SQLServerConnector,
)
from app.services.protected_postgresql_discovery import (
    PostgreSQLDiscoveryObservation,
)
from app.services.protected_sqlserver_discovery import (
    SQLServerDiscoveryObservation,
    SQLServerObservedObject,
    SQLServerObservedField,
)
from app.services.trusted_database_verification import (
    InventoryObject,
    InventoryField,
    MAX_OBJECTS,
    MAX_FIELDS,
)


class ProtectedMetadataAdapterError(ValueError):
    """Protected metadata could not be normalized."""


def _require(condition):
    if not condition:
        raise ProtectedMetadataAdapterError(
            "Protected metadata normalization failed."
        )


def _text(value, maximum=255):
    return (
        type(value) is str
        and 0 < len(value) <= maximum
        and value == value.strip()
        and all(ord(c) >= 32 and ord(c) != 127 for c in value)
    )


@dataclass(frozen=True)
class NormalizedProtectedObject:
    schema_name: str = field(repr=False)
    object_name: str = field(repr=False)
    object_type: str
    native_name: str = field(repr=False)
    fields: tuple[DiscoveredField, ...] = field(repr=False)

    def to_discovered_object(self):
        """Return a fresh persistence-compatible object."""

        return DiscoveredObject(
            object_type=self.object_type,
            object_name=self.object_name,
            native_name=self.native_name,
            schema_name=self.schema_name,
            catalog_name=None,
            row_count=None,
            fields=list(self.fields),
        )

    def to_inventory_object(self):
        return InventoryObject(
            schema=self.schema_name,
            name=self.object_name,
            object_type=self.object_type,
            fields=tuple(
                InventoryField(
                    name=item.field_name,
                    ordinal=item.ordinal_position,
                )
                for item in self.fields
            ),
        )


@dataclass(frozen=True)
class NormalizedProtectedMetadata:
    source_type: str
    objects: tuple[NormalizedProtectedObject, ...] = field(
        repr=False
    )
    field_count: int

    history_eligible: bool = field(
        default=False,
        init=False,
    )

    @property
    def inventory(self):
        return tuple(
            item.to_inventory_object()
            for item in self.objects
        )


def _normalize_sqlserver_field(item):
    _require(type(item) is SQLServerObservedField)
    _require(_text(item.native_data_type))

    return DiscoveredField(
        field_name=item.field_name,
        ordinal_position=item.ordinal_position,
        native_data_type=item.native_data_type,
        normalized_data_type=(
            SQLServerConnector._normalize_data_type(
                item.native_data_type
            )
        ),
        max_length=item.max_length,
        numeric_precision=item.precision,
        numeric_scale=item.scale,
        is_nullable=item.is_nullable,
        is_primary_key=item.is_primary_key,
        is_unique=item.is_unique,
    )


def _validate_field(item, source_type):
    _require(type(item) is DiscoveredField)
    _require(_text(item.field_name))
    _require(_text(item.native_data_type))
    _require(_text(item.normalized_data_type))

    _require(
        type(item.ordinal_position) is int
        and item.ordinal_position > 0
    )

    for value in (
        item.max_length,
        item.numeric_precision,
    ):
        _require(
            value is None
            or (
                type(value) is int
                and value >= 0
            )
        )

    scale = item.numeric_scale
    _require(
        scale is None or (
            type(scale) is int
            and (
                -1000 <= scale <= 1000
                if source_type == "postgresql"
                else 0 <= scale <= 38
            )
            and (scale >= 0 or (
                item.numeric_precision is not None
                and item.native_data_type.startswith("numeric(")
            ))
        )
    )
    _require(type(item.is_nullable) is bool)
    _require(type(item.is_primary_key) is bool)
    _require(type(item.is_unique) is bool)

    # Default expressions and comments can contain sensitive
    # literals. Do not transfer them in this internal adapter.
    return replace(
        item,
        default_value=None,
        source_comment=None,
    )


def normalize_protected_metadata(
    observation,
) -> NormalizedProtectedMetadata:
    """Adapt a protected observation without reopening its source."""

    try:
        if type(observation) is PostgreSQLDiscoveryObservation:
            source_type = "postgresql"

        elif type(observation) is SQLServerDiscoveryObservation:
            source_type = "sql_server"

        else:
            raise ProtectedMetadataAdapterError(
                "Unsupported protected observation."
            )

        _require(observation.history_eligible is False)
        _require(type(observation.objects) is tuple)
        _require(len(observation.objects) <= MAX_OBJECTS)

        allowed_types = {"table", "view"}

        if source_type == "postgresql":
            allowed_types.add("materialized_view")

        objects = []
        object_keys = set()
        native_names = set()
        field_count = 0

        for obj in observation.objects:
            if source_type == "postgresql":
                _require(type(obj) is DiscoveredObject)
                _require(type(obj.fields) is list)
                _require(obj.catalog_name is None)
                _require(obj.row_count is None)

            else:
                _require(type(obj) is SQLServerObservedObject)
                _require(type(obj.fields) is tuple)

            _require(_text(obj.schema_name))
            _require(_text(obj.object_name))
            _require(obj.object_type in allowed_types)

            key = (obj.schema_name, obj.object_name)

            _require(key not in object_keys)
            object_keys.add(key)

            # Preserve compatibility with existing connector
            # naming, but reject ambiguous dotted identifiers.
            _require("." not in obj.schema_name)
            _require("." not in obj.object_name)

            native_name = (
                f"{obj.schema_name}.{obj.object_name}"
            )

            _require(len(native_name) <= 255)
            _require(native_name not in native_names)
            native_names.add(native_name)

            if source_type == "postgresql":
                _require(obj.native_name == native_name)

            _require(len(obj.fields) > 0)

            field_count += len(obj.fields)
            _require(field_count <= MAX_FIELDS)

            fields = []
            names = set()
            ordinals = set()

            for item in obj.fields:
                if source_type == "sql_server":
                    item = _normalize_sqlserver_field(item)

                item = _validate_field(item, source_type)

                _require(item.field_name not in names)
                _require(item.ordinal_position not in ordinals)

                names.add(item.field_name)
                ordinals.add(item.ordinal_position)
                fields.append(item)

            objects.append(
                NormalizedProtectedObject(
                    schema_name=obj.schema_name,
                    object_name=obj.object_name,
                    object_type=obj.object_type,
                    native_name=native_name,
                    fields=tuple(fields),
                )
            )

        return NormalizedProtectedMetadata(
            source_type=source_type,
            objects=tuple(objects),
            field_count=field_count,
        )

    except ProtectedMetadataAdapterError:
        raise

    except Exception:
        raise ProtectedMetadataAdapterError(
            "Protected metadata normalization failed."
        ) from None
