from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

import app.db.base
from app.models.client import Client
from app.models.project import Project
from app.models.data_source import DataSource
from app.models.scan import Scan
from app.models.schema_snapshot import SchemaSnapshotRecord
from app.services.schema_change_detection import (
    FieldSnapshot,
    ObjectIdentity,
    ObjectSnapshot,
    SchemaSnapshot,
)
from app.services.schema_snapshot_persistence import (
    build_schema_snapshot,
    decode_snapshot,
    encode_snapshot,
    persist_schema_snapshot,
)


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    tables = [
        Client.__table__,
        Project.__table__,
        DataSource.__table__,
        Scan.__table__,
        SchemaSnapshotRecord.__table__,
    ]

    Client.metadata.create_all(engine, tables=tables)

    with Session(engine) as session:
        yield session

    engine.dispose()


def create_source(db):
    client_id = uuid4()
    project_id = uuid4()
    source_id = uuid4()

    db.execute(
        Client.__table__.insert().values(
            id=client_id,
            name=f"Client {client_id}",
        )
    )

    db.execute(
        Project.__table__.insert().values(
            id=project_id,
            client_id=client_id,
            name=f"Project {project_id}",
        )
    )

    db.execute(
        DataSource.__table__.insert().values(
            id=source_id,
            project_id=project_id,
            name=f"Source {source_id}",
            source_type="csv",
            connection_mode="file",
            is_active=True,
        )
    )

    db.commit()

    return source_id


def create_scan(db, source_id, offset=0, **kwargs):
    values = {
        "id": uuid4(),
        "data_source_id": source_id,
        "scan_type": "metadata",
        "status": "completed",
        "started_at": NOW + timedelta(seconds=offset),
        "completed_at": NOW + timedelta(seconds=offset + 1),
    }

    values.update(kwargs)

    scan = Scan(**values)
    db.add(scan)
    db.commit()

    return scan.id


def snapshot(source_id, names=("latitude",), scope="test-scope"):
    return SchemaSnapshot(
        data_source_id=source_id,
        scope_id=scope,
        objects=(
            ObjectSnapshot(
                identity=ObjectIdentity(None, None, "locations"),
                object_type="table",
                fields=tuple(
                    FieldSnapshot(
                        field_name=name,
                        ordinal_position=index + 1,
                        native_data_type="numeric",
                        default_value="synthetic-sensitive-default",
                    )
                    for index, name in enumerate(names)
                ),
            ),
        ),
        complete=True,
        scan_status="completed",
    )


def persist(db, scan_id, current):
    return persist_schema_snapshot(
        db,
        scan_id,
        current,
        completeness_verified=True,
    )


def test_first_scan_establishes_baseline(db):
    source = create_source(db)
    scan = create_scan(db, source)

    record = persist(db, scan, snapshot(source))

    assert record.previous_scan_id is None
    assert record.change_payload == []

    db.commit()

    assert db.get(SchemaSnapshotRecord, scan) is not None


def test_rescan_records_added_field(db):
    source = create_source(db)
    first = create_scan(db, source)
    persist(db, first, snapshot(source))
    db.commit()

    second = create_scan(db, source, 10)

    record = persist(
        db,
        second,
        snapshot(source, ("latitude", "longitude")),
    )

    assert record.previous_scan_id == first
    assert len(record.change_payload) == 1
    assert record.change_payload[0]["change_type"] == "field_added"
    assert record.change_payload[0]["field_name"] == "longitude"


def test_rescan_records_removed_field(db):
    source = create_source(db)
    first = create_scan(db, source)

    persist(
        db,
        first,
        snapshot(source, ("latitude", "longitude")),
    )

    db.commit()

    second = create_scan(db, source, 10)
    record = persist(db, second, snapshot(source))

    assert len(record.change_payload) == 1
    assert record.change_payload[0]["change_type"] == "field_removed"


def test_removal_not_repeated(db):
    source = create_source(db)
    first = create_scan(db, source)

    persist(
        db,
        first,
        snapshot(source, ("latitude", "longitude")),
    )

    db.commit()

    second = create_scan(db, source, 10)
    persist(db, second, snapshot(source))
    db.commit()

    third = create_scan(db, source, 20)
    record = persist(db, third, snapshot(source))

    assert record.previous_scan_id == second
    assert record.change_payload == []


def test_new_scope_establishes_separate_baseline(db):
    source = create_source(db)
    first = create_scan(db, source)

    persist(db, first, snapshot(source))
    db.commit()

    second = create_scan(db, source, 10)

    record = persist(
        db,
        second,
        snapshot(source, scope="different-scope"),
    )

    assert record.previous_scan_id is None
    assert record.change_payload == []


def test_cross_source_scan_rejected(db):
    first_source = create_source(db)
    second_source = create_source(db)
    scan = create_scan(db, first_source)

    with pytest.raises(ValueError, match="Completed metadata"):
        persist(db, scan, snapshot(second_source))


def test_duplicate_scan_rejected(db):
    source = create_source(db)
    scan = create_scan(db, source)

    persist(db, scan, snapshot(source))
    db.commit()

    with pytest.raises(ValueError, match="already exists"):
        persist(db, scan, snapshot(source))


def test_out_of_order_scan_rejected(db):
    source = create_source(db)
    earlier = create_scan(db, source)
    later = create_scan(db, source, 10)

    persist(db, later, snapshot(source))
    db.commit()

    with pytest.raises(ValueError, match="Out-of-order"):
        persist(db, earlier, snapshot(source))


@pytest.mark.parametrize(
    "status",
    ["pending", "running", "failed", "cancelled"],
)
def test_unsuccessful_scan_rejected(db, status):
    source = create_source(db)
    scan = create_scan(db, source, status=status)

    with pytest.raises(ValueError, match="Completed metadata"):
        persist(db, scan, snapshot(source))


def test_non_metadata_scan_rejected(db):
    source = create_source(db)

    scan = create_scan(
        db,
        source,
        scan_type="profiling",
    )

    with pytest.raises(ValueError, match="Completed metadata"):
        persist(db, scan, snapshot(source))


def test_unverified_completeness_rejected(db):
    source = create_source(db)
    scan = create_scan(db, source)

    with pytest.raises(ValueError, match="visibility"):
        persist_schema_snapshot(
            db,
            scan,
            snapshot(source),
            completeness_verified=False,
        )


def test_incomplete_snapshot_rejected(db):
    source = create_source(db)
    scan = create_scan(db, source)

    with pytest.raises(ValueError, match="complete successful"):
        persist(
            db,
            scan,
            replace(snapshot(source), complete=False),
        )


def test_rollback_removes_staged_history(db):
    source = create_source(db)
    scan = create_scan(db, source)

    persist(db, scan, snapshot(source))

    db.rollback()

    assert db.get(SchemaSnapshotRecord, scan) is None


def test_default_expression_not_persisted(db):
    source = create_source(db)
    scan = create_scan(db, source)

    record = persist(db, scan, snapshot(source))

    assert "synthetic-sensitive-default" not in str(
        record.snapshot_payload
    )

    assert record.snapshot_payload["objects"][0]["fields"][0][
        "default_value"
    ] is None


def test_serialization_round_trip():
    source = uuid4()
    original = snapshot(source)

    payload = encode_snapshot(original)

    restored = decode_snapshot(
        source,
        original.scope_id,
        payload,
    )

    assert encode_snapshot(restored) == payload


def test_deterministic_serialization():
    original = snapshot(
        uuid4(),
        ("latitude", "longitude"),
    )

    obj = original.objects[0]

    reordered = replace(
        original,
        objects=(
            replace(obj, fields=obj.fields[::-1]),
        ),
    )

    assert encode_snapshot(original) == encode_snapshot(reordered)


def test_discovery_adapter():
    source = uuid4()

    field = SimpleNamespace(
        field_name="latitude",
        ordinal_position=1,
        native_data_type="numeric",
        normalized_data_type="decimal",
        max_length=None,
        numeric_precision=10,
        numeric_scale=4,
        is_nullable=True,
        is_primary_key=False,
        is_unique=False,
    )

    obj = SimpleNamespace(
        catalog_name=None,
        schema_name=None,
        object_name="locations",
        object_type="table",
        fields=[field],
    )

    current = build_schema_snapshot(
        source,
        "test-scope",
        [obj],
        completeness_verified=True,
    )

    assert current.data_source_id == source
    assert current.objects[0].fields[0].numeric_precision == 10


def test_discovery_adapter_rejects_unverified_scope():
    with pytest.raises(ValueError, match="visibility"):
        build_schema_snapshot(
            uuid4(),
            "test-scope",
            [],
            completeness_verified=False,
        )
