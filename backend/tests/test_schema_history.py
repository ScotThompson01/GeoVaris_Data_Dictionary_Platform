"""WP13 historical schema service regression coverage."""

from datetime import datetime, timedelta, timezone
from uuid import UUID
import json

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.services.schema_change_detection import (
    FieldSnapshot,
    ObjectIdentity,
    ObjectSnapshot,
    SchemaSnapshot,
)
from app.services.schema_snapshot_persistence import (
    FORMAT_VERSION,
    encode_snapshot,
)
from app.services.schema_history import (
    list_schema_history,
    get_schema_snapshot,
    compare_schema_history,
)


USER = UUID(int=101)
OTHER_USER = UUID(int=102)
PROJECT = UUID(int=201)
SOURCE = UUID(int=301)
OTHER_SOURCE = UUID(int=302)
FIRST = UUID(int=401)
SECOND = UUID(int=402)
OTHER_SCAN = UUID(int=403)
NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def payload(length=80):
    snapshot = SchemaSnapshot(
        data_source_id=SOURCE,
        scope_id="verified-history-scope",
        objects=(
            ObjectSnapshot(
                identity=ObjectIdentity(
                    None, "dbo", "customers"
                ),
                object_type="table",
                fields=(
                    FieldSnapshot(
                        field_name="name",
                        ordinal_position=1,
                        native_data_type="nvarchar",
                        max_length=length,
                        is_nullable=False,
                    ),
                ),
            ),
        ),
        complete=True,
        scan_status="completed",
    )

    return encode_snapshot(snapshot)


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    with engine.begin() as connection:
        for statement in (
            """
            CREATE TABLE data_sources (
                id TEXT PRIMARY KEY,
                project_id TEXT,
                is_active BOOLEAN
            )
            """,
            """
            CREATE TABLE project_access (
                id TEXT PRIMARY KEY,
                user_id TEXT,
                project_id TEXT
            )
            """,
            """
            CREATE TABLE scans (
                id TEXT PRIMARY KEY,
                data_source_id TEXT,
                scan_type TEXT,
                status TEXT,
                started_at DATETIME,
                completed_at DATETIME
            )
            """,
            """
            CREATE TABLE schema_snapshots (
                scan_id TEXT PRIMARY KEY,
                data_source_id TEXT,
                previous_scan_id TEXT,
                scope_id TEXT,
                format_version TEXT,
                snapshot_payload JSON,
                change_payload JSON,
                created_at DATETIME
            )
            """,
        ):
            connection.execute(text(statement))

        connection.execute(
            text("""
                INSERT INTO data_sources
                VALUES (:id, :project, 1)
            """),
            {"id": SOURCE.hex, "project": PROJECT.hex},
        )

        connection.execute(
            text("""
                INSERT INTO data_sources
                VALUES (:id, :project, 1)
            """),
            {"id": OTHER_SOURCE.hex, "project": UUID(int=202).hex},
        )

        connection.execute(
            text("""
                INSERT INTO project_access
                VALUES (:id, :user, :project)
            """),
            {
                "id": UUID(int=501).hex,
                "user": USER.hex,
                "project": PROJECT.hex,
            },
        )

        for index, scan_id, source_id, length in (
            (0, FIRST, SOURCE, 80),
            (1, SECOND, SOURCE, 120),
            (2, OTHER_SCAN, OTHER_SOURCE, 100),
        ):
            started = NOW + timedelta(hours=index)
            completed = started + timedelta(minutes=1)

            connection.execute(
                text("""
                    INSERT INTO scans
                    VALUES (
                        :id, :source, 'metadata',
                        'completed', :started, :completed
                    )
                """),
                {
                    "id": scan_id.hex,
                    "source": source_id.hex,
                    "started": started.isoformat(),
                    "completed": completed.isoformat(),
                },
            )

            connection.execute(
                text("""
                    INSERT INTO schema_snapshots
                    VALUES (
                        :scan, :source, :previous,
                        :scope, :version, :payload,
                        '[]', :created
                    )
                """),
                {
                    "scan": scan_id.hex,
                    "source": source_id.hex,
                    "previous": (
                        FIRST.hex if scan_id == SECOND else None
                    ),
                    "scope": "verified-history-scope",
                    "version": FORMAT_VERSION,
                    "payload": json.dumps(payload(length)),
                    "created": completed.isoformat(),
                },
            )

    with Session(engine) as session:
        yield session

    engine.dispose()


def history(db, **kwargs):
    return list_schema_history(
        db, user_id=USER, data_source_id=SOURCE, **kwargs
    )


def detail(db, scan_id=FIRST):
    return get_schema_snapshot(
        db,
        user_id=USER,
        data_source_id=SOURCE,
        scan_id=scan_id,
    )


def comparison(db, **kwargs):
    values = {
        "user_id": USER,
        "data_source_id": SOURCE,
        "previous_scan_id": FIRST,
        "current_scan_id": SECOND,
    }
    values.update(kwargs)

    return compare_schema_history(db, **values)


def test_history_returns_exact_inventory(db):
    result = history(db)
    assert result.total == 2
    assert len(result.items) == 2


def test_history_newest_first(db):
    assert [item.scan_id for item in history(db).items] == [
        SECOND, FIRST
    ]


def test_history_preserves_predecessor(db):
    assert history(db).items[0].previous_scan_id == FIRST


def test_history_pagination(db):
    result = history(db, offset=1, limit=1)
    assert result.total == 2
    assert result.items[0].scan_id == FIRST


def test_history_empty_page(db):
    assert history(db, offset=20).items == []


@pytest.mark.parametrize(
    ("offset", "limit"),
    [
        (-1, 10),
        (0, 0),
        (0, 101),
        (True, 10),
        (0, False),
        (1000001, 10),
    ],
)
def test_history_invalid_pagination(db, offset, limit):
    with pytest.raises(HTTPException) as error:
        history(db, offset=offset, limit=limit)

    assert error.value.status_code == 422


def test_history_rejects_unauthorized_user(db):
    with pytest.raises(HTTPException) as error:
        list_schema_history(
            db,
            user_id=OTHER_USER,
            data_source_id=SOURCE,
        )

    assert error.value.status_code == 404


def test_history_rejects_cross_project_source(db):
    with pytest.raises(HTTPException) as error:
        list_schema_history(
            db,
            user_id=USER,
            data_source_id=OTHER_SOURCE,
        )

    assert error.value.status_code == 404


def test_history_rejects_inactive_source(db):
    db.execute(text("UPDATE data_sources SET is_active = 0"))

    with pytest.raises(HTTPException) as error:
        history(db)

    assert error.value.status_code == 404


@pytest.mark.parametrize(
    "status",
    ["pending", "running", "failed", "cancelled"],
)
def test_history_excludes_incomplete_scans(db, status):
    db.execute(
        text("UPDATE scans SET status = :status"),
        {"status": status},
    )

    assert history(db).total == 0


def test_history_excludes_nonmetadata_scans(db):
    db.execute(text("UPDATE scans SET scan_type = 'profiling'"))

    assert history(db).total == 0


def test_history_excludes_missing_completion(db):
    db.execute(text("UPDATE scans SET completed_at = NULL"))

    assert history(db).total == 0


def test_snapshot_object_inventory(db):
    result = detail(db)

    assert result.object_count == 1
    assert result.field_count == 1


def test_snapshot_namespace(db):
    obj = detail(db).objects[0]

    assert obj.catalog_name is None
    assert obj.schema_name == "dbo"
    assert obj.object_name == "customers"


def test_snapshot_technical_attributes(db):
    item = detail(db).objects[0].fields[0]

    assert item.field_name == "name"
    assert item.max_length == 80
    assert item.is_nullable is False


def test_snapshot_excludes_default_values(db):
    assert "default_value" not in detail(db).model_dump_json()


def test_snapshot_excludes_internal_scope(db):
    assert "verified-history-scope" not in detail(db).model_dump_json()


def test_snapshot_rejects_cross_source_scan(db):
    with pytest.raises(HTTPException) as error:
        detail(db, OTHER_SCAN)

    assert error.value.status_code == 404


def test_snapshot_rejects_missing_scan(db):
    with pytest.raises(HTTPException) as error:
        detail(db, UUID(int=999))

    assert error.value.status_code == 404


def test_snapshot_rejects_unknown_format(db):
    db.execute(
        text("UPDATE schema_snapshots SET format_version = '999'")
    )

    with pytest.raises(HTTPException) as error:
        detail(db)

    assert error.value.status_code == 409


def test_snapshot_rejects_invalid_payload(db):
    db.execute(
        text("UPDATE schema_snapshots SET snapshot_payload = '{}'")
    )

    with pytest.raises(HTTPException) as error:
        detail(db)

    assert error.value.status_code == 409


def test_compare_exact_change(db):
    result = comparison(db)

    assert result.total == 1
    assert result.changes[0].attribute == "max_length"


def test_compare_before_after(db):
    change = comparison(db).changes[0]

    assert change.previous_value == 80
    assert change.current_value == 120


def test_compare_severity(db):
    result = comparison(db)

    assert result.severity.medium == 1
    assert result.severity.high == 0
    assert result.severity.informational == 0


def test_compare_empty_page_preserves_totals(db):
    result = comparison(db, offset=1, limit=1)

    assert result.total == 1
    assert result.severity.medium == 1
    assert result.changes == []


def test_compare_different_scopes_rejected(db):
    db.execute(
        text("""
            UPDATE schema_snapshots
            SET scope_id = 'different'
            WHERE scan_id = :scan
        """),
        {"scan": SECOND.hex},
    )

    with pytest.raises(HTTPException) as error:
        comparison(db)

    assert error.value.status_code == 409


def test_compare_reversed_scans_rejected(db):
    with pytest.raises(HTTPException) as error:
        comparison(
            db,
            previous_scan_id=SECOND,
            current_scan_id=FIRST,
        )

    assert error.value.status_code == 422


def test_compare_identical_scan_rejected(db):
    with pytest.raises(HTTPException) as error:
        comparison(db, current_scan_id=FIRST)

    assert error.value.status_code == 422


def test_compare_unauthorized_user_rejected(db):
    with pytest.raises(HTTPException) as error:
        comparison(db, user_id=OTHER_USER)

    assert error.value.status_code == 404


def test_compare_cross_source_rejected(db):
    with pytest.raises(HTTPException) as error:
        comparison(db, current_scan_id=OTHER_SCAN)

    assert error.value.status_code == 404


def test_compare_unchanged_metadata(db):
    db.execute(
        text("""
            UPDATE schema_snapshots
            SET snapshot_payload = :payload
            WHERE scan_id = :scan
        """),
        {"payload": json.dumps(payload(80)), "scan": SECOND.hex},
    )

    assert comparison(db).total == 0


def test_read_services_do_not_commit(db):
    db.execute(
        text("UPDATE data_sources SET is_active = 1")
    )

    history(db)
    detail(db)
    comparison(db)

    assert db.in_transaction()


def test_revoked_permission_rejected(db):
    assert history(db).total == 2

    db.execute(text("DELETE FROM project_access"))

    with pytest.raises(HTTPException) as error:
        history(db)

    assert error.value.status_code == 404
