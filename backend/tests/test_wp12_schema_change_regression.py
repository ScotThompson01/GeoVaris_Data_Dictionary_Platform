"""WP12 permanent technical schema change regression coverage."""

from dataclasses import replace
from uuid import UUID

import pytest

from app.services.schema_change_detection import (
    FieldSnapshot,
    ObjectIdentity,
    ObjectSnapshot,
    SchemaSnapshot,
    compare_schema_snapshots,
)


SOURCE_ID = UUID("00000000-0000-0000-0000-000000000012")


def _snapshot(field):
    return SchemaSnapshot(
        data_source_id=SOURCE_ID,
        scope_id="wp12-verified-scope",
        objects=(
            ObjectSnapshot(
                identity=ObjectIdentity(None, "dbo", "accounts"),
                object_type="table",
                fields=(field,),
            ),
        ),
        complete=True,
        scan_status="completed",
    )


@pytest.mark.parametrize(
    ("attribute", "before", "after", "severity"),
    [
        pytest.param(
            "is_nullable", False, True, "medium",
            id="required-to-nullable",
        ),
        pytest.param(
            "is_nullable", True, False, "medium",
            id="nullable-to-required",
        ),
        pytest.param(
            "numeric_scale", -2, -1, "medium",
            id="negative-numeric-scale",
        ),
        pytest.param(
            "max_length", 80, 120, "medium",
            id="character-capacity",
        ),
        pytest.param(
            "is_primary_key", False, True, "high",
            id="primary-key-added",
        ),
        pytest.param(
            "is_unique", False, True, "high",
            id="unique-constraint-added",
        ),
        pytest.param(
            "numeric_precision", 8, 12, "medium",
            id="numeric-precision",
        ),
        pytest.param(
            "native_data_type", "int", "bigint", "high",
            id="integer-type-change",
        ),
    ],
)
def test_wp12_technical_change_round_trip(
    attribute, before, after, severity
):
    original = FieldSnapshot(
        field_name="customer_id",
        ordinal_position=1,
        **{attribute: before},
    )

    revised = replace(original, **{attribute: after})

    baseline = _snapshot(original)
    current = _snapshot(revised)

    changes = compare_schema_snapshots(baseline, current)

    assert len(changes) == 1

    change = changes[0]

    assert change.data_source_id == SOURCE_ID
    assert change.object_identity == ObjectIdentity(
        None, "dbo", "accounts"
    )
    assert change.field_name == "customer_id"
    assert change.change_type == "field_modified"
    assert change.attribute == attribute
    assert change.severity == severity
    assert change.previous_value == before
    assert change.current_value == after
    assert type(change.previous_value) is type(before)
    assert type(change.current_value) is type(after)
    assert change.values_redacted is False

    reverse = compare_schema_snapshots(current, baseline)

    assert len(reverse) == 1
    assert reverse[0].attribute == attribute
    assert reverse[0].severity == severity
    assert reverse[0].previous_value == after
    assert reverse[0].current_value == before

    assert compare_schema_snapshots(current, current) == ()
    assert compare_schema_snapshots(baseline, baseline) == ()

    assert getattr(original, attribute) == before
    assert getattr(revised, attribute) == after
