from dataclasses import FrozenInstanceError, asdict, replace
from uuid import UUID

import pytest

from app.services.schema_change_detection import (
    FieldSnapshot,
    ObjectIdentity,
    ObjectSnapshot,
    SchemaSnapshot,
    compare_schema_snapshots,
)


SOURCE = UUID("00000000-0000-0000-0000-000000000001")
OTHER = UUID("00000000-0000-0000-0000-000000000002")


def field(name="latitude", **kwargs):
    values = {
        "field_name": name,
        "ordinal_position": 1,
        "native_data_type": "numeric",
        "normalized_data_type": "decimal",
        "numeric_precision": 10,
        "numeric_scale": 4,
        "is_nullable": True,
    }
    values.update(kwargs)
    return FieldSnapshot(**values)


def obj(name="locations", fields=None, **kwargs):
    values = {
        "identity": ObjectIdentity("catalog", "public", name),
        "object_type": "table",
        "fields": (field(),) if fields is None else fields,
    }
    values.update(kwargs)
    return ObjectSnapshot(**values)


def snapshot(*objects, **kwargs):
    values = {
        "data_source_id": SOURCE,
        "scope_id": "verified-test-scope",
        "objects": tuple(objects),
        "complete": True,
        "scan_status": "completed",
    }
    values.update(kwargs)
    return SchemaSnapshot(**values)


def compare_fields(before, after):
    return compare_schema_snapshots(
        snapshot(obj(fields=(before,))),
        snapshot(obj(fields=(after,))),
    )


def test_identical_snapshots():
    baseline = snapshot(obj())
    assert compare_schema_snapshots(baseline, baseline) == ()


def test_empty_snapshots():
    assert compare_schema_snapshots(snapshot(), snapshot()) == ()


def test_added_object():
    changes = compare_schema_snapshots(
        snapshot(), snapshot(obj())
    )
    assert len(changes) == 1
    assert changes[0].change_type == "object_added"
    assert changes[0].severity == "informational"
    assert changes[0].data_source_id == SOURCE


def test_removed_object():
    changes = compare_schema_snapshots(
        snapshot(obj()), snapshot()
    )
    assert len(changes) == 1
    assert changes[0].change_type == "object_removed"
    assert changes[0].severity == "high"


def test_added_field():
    changes = compare_schema_snapshots(
        snapshot(obj()),
        snapshot(obj(fields=(
            field(),
            field("longitude", ordinal_position=2),
        ))),
    )
    assert len(changes) == 1
    assert changes[0].change_type == "field_added"
    assert changes[0].field_name == "longitude"


def test_removed_field():
    changes = compare_schema_snapshots(
        snapshot(obj()),
        snapshot(obj(fields=())),
    )
    assert len(changes) == 1
    assert changes[0].change_type == "field_removed"
    assert changes[0].severity == "high"


@pytest.mark.parametrize(
    "attribute,value,severity",
    [
        ("ordinal_position", 2, "informational"),
        ("native_data_type", "integer", "high"),
        ("normalized_data_type", "integer", "high"),
        ("max_length", 255, "medium"),
        ("numeric_precision", 12, "medium"),
        ("numeric_scale", 6, "medium"),
        ("is_nullable", False, "medium"),
        ("is_primary_key", True, "high"),
        ("is_unique", True, "high"),
    ],
)
def test_field_attribute_change(attribute, value, severity):
    before = field()
    after = replace(before, **{attribute: value})
    changes = compare_fields(before, after)

    assert len(changes) == 1
    change = changes[0]

    assert change.change_type == "field_modified"
    assert change.attribute == attribute
    assert change.previous_value == getattr(before, attribute)
    assert change.current_value == value
    assert change.severity == severity
    assert not change.values_redacted


def test_default_expression_redacted():
    before = field(default_value="synthetic-private-before")
    after = field(default_value="synthetic-private-after")

    changes = compare_fields(before, after)

    assert len(changes) == 1
    assert changes[0].attribute == "default_value"
    assert changes[0].values_redacted
    assert changes[0].previous_value is None
    assert changes[0].current_value is None
    assert "synthetic-private" not in repr(changes)


def test_unchanged_default():
    before = field(default_value="synthetic")
    assert compare_fields(before, before) == ()


def test_default_removed():
    changes = compare_fields(
        field(default_value="synthetic"),
        field(default_value=None),
    )
    assert len(changes) == 1
    assert changes[0].values_redacted


def test_object_type_changed():
    changes = compare_schema_snapshots(
        snapshot(obj()),
        snapshot(obj(object_type="view")),
    )
    assert len(changes) == 1
    assert changes[0].change_type == "object_modified"
    assert changes[0].attribute == "object_type"
    assert changes[0].previous_value == "table"
    assert changes[0].current_value == "view"


@pytest.mark.parametrize(
    "status",
    ["failed", "running", "pending", "cancelled", "unknown"],
)
@pytest.mark.parametrize("side", ["previous", "current"])
def test_unsuccessful_snapshot_rejected(status, side):
    good = snapshot(obj())
    bad = replace(good, scan_status=status)

    previous, current = (
        (bad, good) if side == "previous" else (good, bad)
    )

    with pytest.raises(ValueError, match="complete successful"):
        compare_schema_snapshots(previous, current)


@pytest.mark.parametrize("side", ["previous", "current"])
def test_incomplete_snapshot_rejected(side):
    good = snapshot(obj())
    bad = snapshot(complete=False)

    previous, current = (
        (bad, good) if side == "previous" else (good, bad)
    )

    with pytest.raises(ValueError, match="complete successful"):
        compare_schema_snapshots(previous, current)


def test_cross_source_rejected():
    with pytest.raises(ValueError, match="Source identities"):
        compare_schema_snapshots(
            snapshot(obj()),
            snapshot(obj(), data_source_id=OTHER),
        )


def test_cross_scope_rejected():
    with pytest.raises(ValueError, match="Discovery scopes"):
        compare_schema_snapshots(
            snapshot(obj()),
            snapshot(obj(), scope_id="different-scope"),
        )


def test_duplicate_objects_rejected():
    with pytest.raises(ValueError, match="Duplicate object"):
        snapshot(obj(), obj())


def test_duplicate_fields_rejected():
    with pytest.raises(ValueError, match="Duplicate field"):
        obj(fields=(field(), field()))


def test_namespace_identity():
    first = obj()
    second = replace(
        first,
        identity=ObjectIdentity("catalog", "other", "locations"),
    )

    changes = compare_schema_snapshots(
        snapshot(first),
        snapshot(first, second),
    )

    assert len(changes) == 1
    assert changes[0].object_identity == second.identity


def test_catalog_identity():
    first = obj()
    second = replace(
        first,
        identity=ObjectIdentity("other", "public", "locations"),
    )

    changes = compare_schema_snapshots(
        snapshot(first),
        snapshot(first, second),
    )

    assert len(changes) == 1
    assert changes[0].change_type == "object_added"


def test_file_namespace_supported():
    file_object = obj(
        identity=ObjectIdentity(None, None, "Sheet1"),
        object_type="worksheet",
    )
    assert len(compare_schema_snapshots(
        snapshot(), snapshot(file_object)
    )) == 1


def test_field_rename_not_inferred():
    changes = compare_fields(
        field("latitude"),
        field("latitude_new"),
    )
    assert {change.change_type for change in changes} == {
        "field_added", "field_removed"
    }


def test_object_rename_not_inferred():
    changes = compare_schema_snapshots(
        snapshot(obj("old_name")),
        snapshot(obj("new_name")),
    )
    assert {change.change_type for change in changes} == {
        "object_added", "object_removed"
    }


def test_case_sensitive_field_identity():
    changes = compare_fields(field("Latitude"), field("latitude"))
    assert len(changes) == 2


def test_case_sensitive_object_identity():
    changes = compare_schema_snapshots(
        snapshot(obj("Locations")),
        snapshot(obj("locations")),
    )
    assert len(changes) == 2


def test_deterministic_order():
    a = obj("a", fields=(field("z"), field("a")))
    b = obj("b")
    changed_a = replace(
        a,
        fields=(
            field("a", is_nullable=False),
            field("z", numeric_precision=12),
        ),
    )

    first = compare_schema_snapshots(
        snapshot(a, b),
        snapshot(changed_a),
    )

    second = compare_schema_snapshots(
        snapshot(b, replace(a, fields=a.fields[::-1])),
        snapshot(replace(changed_a, fields=changed_a.fields[::-1])),
    )

    assert first == second
    assert len(first) == 3


def test_inputs_unchanged():
    before = snapshot(obj())
    after = snapshot(obj(fields=(field(is_nullable=False),)))

    before_copy = asdict(before)
    after_copy = asdict(after)

    compare_schema_snapshots(before, after)

    assert asdict(before) == before_copy
    assert asdict(after) == after_copy


def test_snapshot_immutable():
    baseline = snapshot(obj())

    with pytest.raises(FrozenInstanceError):
        baseline.complete = False


@pytest.mark.parametrize("name", ["", " ", "bad\x00name"])
def test_invalid_field_identity(name):
    with pytest.raises(ValueError, match="identifier"):
        field(name)


@pytest.mark.parametrize("ordinal", [0, -1, True, "1"])
def test_invalid_ordinal(ordinal):
    with pytest.raises(ValueError, match="ordinal"):
        field(ordinal_position=ordinal)


def test_invalid_numeric_metadata():
    with pytest.raises(ValueError, match="numeric"):
        field(numeric_precision=True)


def test_negative_numeric_scale_supported():
    assert field(numeric_scale=-2).numeric_scale == -2


def test_invalid_nullability():
    with pytest.raises(ValueError, match="nullability"):
        field(is_nullable="true")


def test_invalid_key_flag():
    with pytest.raises(ValueError, match="key"):
        field(is_primary_key=1)


def test_invalid_completeness_flag():
    with pytest.raises(ValueError, match="completeness"):
        snapshot(complete=1)


def test_mutable_object_collection_rejected():
    with pytest.raises(ValueError, match="immutable"):
        snapshot(objects=[obj()])


def test_mutable_field_collection_rejected():
    with pytest.raises(ValueError, match="immutable"):
        obj(fields=[field()])


def test_multiple_attribute_changes():
    changes = compare_fields(
        field(),
        field(
            native_data_type="integer",
            numeric_precision=12,
            is_nullable=False,
        ),
    )

    assert len(changes) == 3
    assert {change.attribute for change in changes} == {
        "native_data_type",
        "numeric_precision",
        "is_nullable",
    }


def test_unknown_to_known_nullability():
    changes = compare_fields(
        field(is_nullable=None),
        field(is_nullable=False),
    )
    assert len(changes) == 1
    assert changes[0].previous_value is None
    assert changes[0].current_value is False


def test_no_governance_properties_in_change():
    changes = compare_schema_snapshots(
        snapshot(),
        snapshot(obj()),
    )

    prohibited = {
        "business_definition",
        "data_owner",
        "data_steward",
        "is_cde",
        "approval_status",
    }

    assert prohibited.isdisjoint(asdict(changes[0]))
