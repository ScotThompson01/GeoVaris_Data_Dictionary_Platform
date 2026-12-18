"""Pure, connector-neutral schema comparison.

Snapshots must represent complete, successful discovery
within the same verified source and discovery scope.

No database, connector, filesystem or network access.
No governance metadata is accepted or modified.
"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID


Severity = Literal["informational", "medium", "high"]

ChangeKind = Literal[
    "object_added",
    "object_removed",
    "object_modified",
    "field_added",
    "field_removed",
    "field_modified",
]


def _identifier(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value
        or not value.strip()
        or "\x00" in value
    ):
        raise ValueError("Invalid metadata identifier.")


@dataclass(frozen=True, slots=True)
class ObjectIdentity:
    catalog_name: str | None
    schema_name: str | None
    object_name: str

    def __post_init__(self) -> None:
        _identifier(self.object_name)

        for value in (self.catalog_name, self.schema_name):
            if value is not None:
                _identifier(value)

    def sort_key(self) -> tuple:
        return (
            self.catalog_name is not None,
            self.catalog_name or "",
            self.schema_name is not None,
            self.schema_name or "",
            self.object_name,
        )


@dataclass(frozen=True, slots=True)
class FieldSnapshot:
    field_name: str
    ordinal_position: int
    native_data_type: str | None = None
    normalized_data_type: str | None = None
    max_length: int | None = None
    numeric_precision: int | None = None
    numeric_scale: int | None = None
    is_nullable: bool | None = None
    is_primary_key: bool = False
    is_unique: bool = False
    default_value: str | None = None

    def __post_init__(self) -> None:
        _identifier(self.field_name)

        if (
            type(self.ordinal_position) is not int
            or self.ordinal_position < 1
        ):
            raise ValueError("Invalid field ordinal.")

        for name in (
            "native_data_type",
            "normalized_data_type",
            "default_value",
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError("Invalid text metadata.")

        for name in (
            "max_length",
            "numeric_precision",
            "numeric_scale",
        ):
            value = getattr(self, name)
            if value is not None and type(value) is not int:
                raise ValueError("Invalid numeric metadata.")

        if (
            self.is_nullable is not None
            and type(self.is_nullable) is not bool
        ):
            raise ValueError("Invalid nullability metadata.")

        if (
            type(self.is_primary_key) is not bool
            or type(self.is_unique) is not bool
        ):
            raise ValueError("Invalid key metadata.")


@dataclass(frozen=True, slots=True)
class ObjectSnapshot:
    identity: ObjectIdentity
    object_type: str
    fields: tuple[FieldSnapshot, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.identity, ObjectIdentity):
            raise ValueError("Invalid object identity.")

        _identifier(self.object_type)

        if not isinstance(self.fields, tuple):
            raise ValueError("Fields must be an immutable tuple.")

        if any(
            not isinstance(field, FieldSnapshot)
            for field in self.fields
        ):
            raise ValueError("Invalid field snapshot.")

        names = [field.field_name for field in self.fields]

        if len(names) != len(set(names)):
            raise ValueError("Duplicate field identity.")


@dataclass(frozen=True, slots=True)
class SchemaSnapshot:
    data_source_id: UUID
    scope_id: str
    objects: tuple[ObjectSnapshot, ...]
    complete: bool
    scan_status: str

    def __post_init__(self) -> None:
        if not isinstance(self.data_source_id, UUID):
            raise ValueError("Invalid source identity.")

        _identifier(self.scope_id)

        if type(self.complete) is not bool:
            raise ValueError("Invalid completeness flag.")

        if not isinstance(self.objects, tuple):
            raise ValueError("Objects must be an immutable tuple.")

        if any(
            not isinstance(obj, ObjectSnapshot)
            for obj in self.objects
        ):
            raise ValueError("Invalid object snapshot.")

        identities = [obj.identity for obj in self.objects]

        if len(identities) != len(set(identities)):
            raise ValueError("Duplicate object identity.")


@dataclass(frozen=True, slots=True)
class SchemaChange:
    data_source_id: UUID
    object_identity: ObjectIdentity
    field_name: str | None
    change_type: ChangeKind
    severity: Severity
    attribute: str | None = None
    previous_value: str | int | bool | None = None
    current_value: str | int | bool | None = None
    values_redacted: bool = False


FIELD_ATTRIBUTES: tuple[tuple[str, Severity], ...] = (
    ("ordinal_position", "informational"),
    ("native_data_type", "high"),
    ("normalized_data_type", "high"),
    ("max_length", "medium"),
    ("numeric_precision", "medium"),
    ("numeric_scale", "medium"),
    ("is_nullable", "medium"),
    ("is_primary_key", "high"),
    ("is_unique", "high"),
    ("default_value", "medium"),
)


def compare_schema_snapshots(
    previous: SchemaSnapshot,
    current: SchemaSnapshot,
) -> tuple[SchemaChange, ...]:
    """Compare two complete snapshots without modifying either.

    Missing objects produce one object-level removal event.
    Their child fields do not produce redundant removal events.

    A rename is represented as removal plus addition.
    Default expressions are compared but never returned.

    Completeness and scope verification are responsibilities
    of the trusted discovery integration layer.
    """

    if previous.data_source_id != current.data_source_id:
        raise ValueError("Source identities do not match.")

    if previous.scope_id != current.scope_id:
        raise ValueError("Discovery scopes do not match.")

    for snapshot in (previous, current):
        if (
            snapshot.complete is not True
            or snapshot.scan_status != "completed"
        ):
            raise ValueError(
                "Comparison requires complete successful snapshots."
            )

    source_id = current.data_source_id

    old_objects = {
        obj.identity: obj for obj in previous.objects
    }
    new_objects = {
        obj.identity: obj for obj in current.objects
    }

    changes: list[SchemaChange] = []

    identities = sorted(
        old_objects.keys() | new_objects.keys(),
        key=ObjectIdentity.sort_key,
    )

    for identity in identities:
        old = old_objects.get(identity)
        new = new_objects.get(identity)

        if old is None:
            changes.append(
                SchemaChange(
                    source_id,
                    identity,
                    None,
                    "object_added",
                    "informational",
                )
            )
            continue

        if new is None:
            changes.append(
                SchemaChange(
                    source_id,
                    identity,
                    None,
                    "object_removed",
                    "high",
                )
            )
            continue

        if old.object_type != new.object_type:
            changes.append(
                SchemaChange(
                    source_id,
                    identity,
                    None,
                    "object_modified",
                    "high",
                    "object_type",
                    old.object_type,
                    new.object_type,
                )
            )

        old_fields = {
            field.field_name: field for field in old.fields
        }
        new_fields = {
            field.field_name: field for field in new.fields
        }

        for name in sorted(
            old_fields.keys() | new_fields.keys()
        ):
            old_field = old_fields.get(name)
            new_field = new_fields.get(name)

            if old_field is None:
                changes.append(
                    SchemaChange(
                        source_id,
                        identity,
                        name,
                        "field_added",
                        "informational",
                    )
                )
                continue

            if new_field is None:
                changes.append(
                    SchemaChange(
                        source_id,
                        identity,
                        name,
                        "field_removed",
                        "high",
                    )
                )
                continue

            for attribute, severity in FIELD_ATTRIBUTES:
                before = getattr(old_field, attribute)
                after = getattr(new_field, attribute)

                if before == after:
                    continue

                redact = attribute == "default_value"

                changes.append(
                    SchemaChange(
                        source_id,
                        identity,
                        name,
                        "field_modified",
                        severity,
                        attribute,
                        None if redact else before,
                        None if redact else after,
                        redact,
                    )
                )

    return tuple(changes)
