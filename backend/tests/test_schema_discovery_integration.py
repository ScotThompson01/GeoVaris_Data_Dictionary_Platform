"""Opt-in integration tests using disposable PostgreSQL."""

import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base
from app.models.client import Client
from app.models.project import Project
from app.models.data_source import DataSource
from app.models.data_field import DataField
from app.models.source_object import SourceObject
from app.models.scan import Scan
from app.models.schema_snapshot import SchemaSnapshotRecord
from app.models.field_governance_metadata import (
    FieldGovernanceMetadata,
)
from app.services.csv_discovery import discover_csv
from app.services.schema_discovery_integration import (
    stage_discovery_history,
)


pytestmark = pytest.mark.skipif(
    os.getenv("GEOVARIS_1570B2_DISPOSABLE_TEST") != "YES",
    reason="Requires explicitly enabled disposable PostgreSQL.",
)


@pytest.fixture
def db():
    url = make_url(os.environ["DATABASE_URL"])

    assert url.drivername == "postgresql+psycopg"
    assert url.host == "migration_test_db"
    assert url.port == 5432
    assert url.database == "geovaris_schema_test"
    assert url.username == "geovaris_schema_test"
    assert not url.query

    engine = create_engine(url, hide_parameters=True)

    with engine.connect() as connection:
        revision = connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()

        assert revision == "0033"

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
            name=f"Test client {client_id}",
        )
    )

    db.execute(
        Project.__table__.insert().values(
            id=project_id,
            client_id=client_id,
            name=f"Test project {project_id}",
        )
    )

    db.execute(
        DataSource.__table__.insert().values(
            id=source_id,
            project_id=project_id,
            name=f"Test source {source_id}",
            source_type="csv",
            connection_mode="file",
            is_active=True,
        )
    )

    db.commit()
    return source_id


def scan_file(db, source_id, path, content, scope="synthetic-scope"):
    path.write_text(content, encoding="utf-8")

    return discover_csv(
        db,
        source_id,
        path,
        verified_scope_id=scope,
    )


def history(db, scan):
    return db.get(SchemaSnapshotRecord, scan.id)


def test_first_discovery_creates_baseline(db, tmp_path):
    source = create_source(db)

    scan = scan_file(
        db, source, tmp_path / "locations.csv",
        "latitude\n28.1\n",
    )

    record = history(db, scan)

    assert scan.status == "completed"
    assert record is not None
    assert record.previous_scan_id is None
    assert record.change_payload == []


def test_rescan_detects_added_field(db, tmp_path):
    source = create_source(db)
    path = tmp_path / "locations.csv"

    first = scan_file(db, source, path, "latitude\n28.1\n")

    second = scan_file(
        db, source, path,
        "latitude,longitude\n28.1,-81.2\n",
    )

    record = history(db, second)

    assert record.previous_scan_id == first.id
    assert any(
        change["change_type"] == "field_added"
        and change["field_name"] == "longitude"
        for change in record.change_payload
    )


def test_removed_field_preserves_governance(db, tmp_path):
    source = create_source(db)
    path = tmp_path / "locations.csv"

    scan_file(
        db, source, path,
        "latitude,longitude\n28.1,-81.2\n",
    )

    field = db.scalar(
        select(DataField)
        .join(SourceObject)
        .where(
            SourceObject.data_source_id == source,
            DataField.field_name == "longitude",
        )
    )

    field_id = field.id

    governance = FieldGovernanceMetadata(
        data_field_id=field_id,
        business_definition="Approved synthetic definition",
    )

    db.add(governance)
    db.commit()

    governance_id = governance.id

    second = scan_file(
        db, source, path,
        "latitude\n28.1\n",
    )

    record = history(db, second)

    assert any(
        change["change_type"] == "field_removed"
        and change["field_name"] == "longitude"
        for change in record.change_payload
    )

    db.expire_all()

    assert db.get(DataField, field_id) is not None

    preserved = db.get(
        FieldGovernanceMetadata,
        governance_id,
    )

    assert preserved.business_definition == (
        "Approved synthetic definition"
    )


def test_unverified_scan_creates_no_history(db, tmp_path):
    source = create_source(db)

    scan = scan_file(
        db, source, tmp_path / "locations.csv",
        "latitude\n28.1\n",
        scope=None,
    )

    assert scan.status == "completed"
    assert history(db, scan) is None


def test_scope_change_establishes_baseline(db, tmp_path):
    source = create_source(db)
    path = tmp_path / "locations.csv"

    scan_file(db, source, path, "latitude\n28.1\n")

    second = scan_file(
        db, source, path,
        "longitude\n-81.2\n",
        scope="different-synthetic-scope",
    )

    record = history(db, second)

    assert record.previous_scan_id is None
    assert record.change_payload == []


def test_failed_discovery_creates_no_history(db, tmp_path):
    source = create_source(db)

    with pytest.raises(FileNotFoundError):
        discover_csv(
            db,
            source,
            tmp_path / "missing.csv",
            verified_scope_id="synthetic-scope",
        )

    scan = db.scalar(
        select(Scan).where(
            Scan.data_source_id == source
        )
    )

    assert scan.status == "failed"
    assert history(db, scan) is None


def test_history_failure_rolls_back_discovery(
    db, tmp_path, monkeypatch
):
    source = create_source(db)

    def reject_history(*args, **kwargs):
        raise ValueError("Synthetic history rejection.")

    monkeypatch.setattr(
        "app.services.csv_discovery.stage_discovery_history",
        reject_history,
    )

    with pytest.raises(ValueError, match="history rejection"):
        scan_file(
            db, source, tmp_path / "locations.csv",
            "latitude\n28.1\n",
        )

    scan = db.scalar(
        select(Scan).where(
            Scan.data_source_id == source
        )
    )

    assert scan.status == "failed"
    assert history(db, scan) is None

    assert db.scalar(
        select(SourceObject).where(
            SourceObject.data_source_id == source
        )
    ) is None


def test_invalid_scope_rejected(db, tmp_path):
    source = create_source(db)

    with pytest.raises(ValueError, match="Invalid verified"):
        scan_file(
            db, source, tmp_path / "locations.csv",
            "latitude\n28.1\n",
            scope=" ",
        )

    scan = db.scalar(
        select(Scan).where(
            Scan.data_source_id == source
        )
    )

    assert scan.status == "failed"
    assert history(db, scan) is None


def test_unverified_helper_is_noop():
    stage_discovery_history(
        None,
        None,
        None,
        verified_scope_id=None,
    )
