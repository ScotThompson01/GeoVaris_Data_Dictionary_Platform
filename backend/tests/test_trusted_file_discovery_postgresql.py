"""Trusted file discovery against disposable PostgreSQL only."""

import os
from uuid import uuid4

import pytest
from openpyxl import Workbook
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import app.db.base
from app.models.client import Client
from app.models.project import Project
from app.models.data_source import DataSource
from app.models.data_field import DataField
from app.models.source_object import SourceObject
from app.models.scan import Scan
from app.models.profiling_result import ProfilingResult
from app.models.file_source_registration import FileSourceRegistration
from app.models.schema_snapshot import SchemaSnapshotRecord
from app.models.field_governance_metadata import FieldGovernanceMetadata
from app.services import trusted_file_discovery as service


pytestmark = pytest.mark.skipif(
    os.getenv("GEOVARIS_C9_DISPOSABLE_TEST") != "YES",
    reason="Requires explicitly enabled disposable PostgreSQL.",
)


@pytest.fixture
def engine():
    url = make_url(os.environ["DATABASE_URL"])

    assert url.drivername == "postgresql+psycopg"
    assert url.host == "migration_test_db"
    assert url.port == 5432
    assert url.database == "geovaris_schema_test"
    assert url.username == "geovaris_schema_test"
    assert not url.query

    engine = create_engine(url, hide_parameters=True)

    try:
        with engine.connect() as connection:
            revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()

            assert revision == "0034"

        yield engine

    finally:
        engine.dispose()


@pytest.fixture
def source(engine, tmp_path, monkeypatch):
    client_id = uuid4()
    project_id = uuid4()
    source_id = uuid4()

    with Session(engine) as db:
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

        db.add(
            FileSourceRegistration(
                data_source_id=source_id,
                registered_file_name="customers.csv",
                registration_revision=1,
                is_active=True,
            )
        )

        db.commit()

    root = tmp_path / str(project_id)
    root.mkdir()

    path = root / "customers.csv"
    path.write_text("id,name\n1,Alice\n2,Bob\n", encoding="utf-8")

    # Authorization is independently tested in the offline suite.
    # This suite isolates actual database transaction behavior.
    monkeypatch.setattr(
        service,
        "require_project_access",
        lambda *args, **kwargs: None,
    )

    return source_id, path, tmp_path


def discover(db, source):
    source_id, _, root = source

    return service.stage_trusted_file_discovery(
        db,
        user_id=uuid4(),
        data_source_id=source_id,
        base_root=root,
    )


def get_fields(db, source_id):
    return db.scalars(
        select(DataField)
        .join(SourceObject)
        .where(SourceObject.data_source_id == source_id)
    ).all()


def get_profiles(db, scan_id):
    return db.scalars(
        select(ProfilingResult)
        .where(ProfilingResult.scan_id == scan_id)
    ).all()


def test_csv_commit_persists_metadata_and_profiles(engine, source):
    with Session(engine) as db:
        scan = discover(db, source)
        scan_id = scan.id
        db.commit()

    with Session(engine) as db:
        assert db.get(Scan, scan_id).status == "completed"

        fields = get_fields(db, source[0])
        assert {f.field_name for f in fields} == {"id", "name"}

        profiles = get_profiles(db, scan_id)
        assert len(profiles) == 2
        assert all(p.row_count == 2 for p in profiles)
        assert all(p.null_count == 0 for p in profiles)

        assert db.get(SchemaSnapshotRecord, scan_id) is None


def test_excel_commit_persists_all_worksheets(engine, source):
    source_id, path, root = source

    with Session(engine) as db:
        db.get(DataSource, source_id).source_type = "excel"

        registration = db.get(FileSourceRegistration, source_id)
        registration.registered_file_name = "customers.xlsx"
        registration.registration_revision = 2

        db.commit()

    workbook = Workbook()
    workbook.active.title = "Customers"
    workbook.active.append(["id", "name"])
    workbook.active.append([1, "Alice"])

    other = workbook.create_sheet("Orders")
    other.append(["order_id"])
    other.append([100])

    workbook.save(path.parent / "customers.xlsx")
    workbook.close()

    with Session(engine) as db:
        scan_id = discover(db, source).id
        db.commit()

    with Session(engine) as db:
        objects = db.scalars(
            select(SourceObject)
            .where(SourceObject.data_source_id == source_id)
        ).all()

        assert {o.object_name for o in objects} == {
            "Customers", "Orders"
        }

        assert len(get_fields(db, source_id)) == 3
        assert len(get_profiles(db, scan_id)) == 3
        assert db.get(SchemaSnapshotRecord, scan_id) is None


def test_rescan_preserves_governance(engine, source):
    with Session(engine) as db:
        first_id = discover(db, source).id
        db.commit()

        field = next(
            f for f in get_fields(db, source[0])
            if f.field_name == "id"
        )

        field_id = field.id

        governance = FieldGovernanceMetadata(
            data_field_id=field_id,
            business_definition="Approved synthetic definition",
        )

        db.add(governance)
        db.commit()

        governance_id = governance.id

    source[1].write_text(
        "id,name,status\n1,Alice,ACTIVE\n",
        encoding="utf-8",
    )

    with Session(engine) as db:
        second_id = discover(db, source).id
        db.commit()

    with Session(engine) as db:
        assert db.get(DataField, field_id) is not None

        assert db.get(
            FieldGovernanceMetadata, governance_id
        ).business_definition == "Approved synthetic definition"

        assert len(get_fields(db, source[0])) == 3
        assert len(get_profiles(db, first_id)) == 2
        assert len(get_profiles(db, second_id)) == 3


def test_caller_rollback_removes_staged_discovery(engine, source):
    with Session(engine) as db:
        scan_id = discover(db, source).id
        db.rollback()

    with Session(engine) as db:
        assert db.get(Scan, scan_id) is None
        assert get_fields(db, source[0]) == []
        assert get_profiles(db, scan_id) == []

        assert db.get(
            FileSourceRegistration, source[0]
        ) is not None


def test_persistence_failure_rolls_back_flushed_metadata(
    engine, source, monkeypatch
):
    original = service.persist_discovered_object

    def fail_after_persist(*args, **kwargs):
        original(*args, **kwargs)
        kwargs["db"].flush()
        raise RuntimeError("Synthetic persistence failure")

    monkeypatch.setattr(
        service,
        "persist_discovered_object",
        fail_after_persist,
    )

    with Session(engine) as db:
        with pytest.raises(service.TrustedFileDiscoveryError):
            discover(db, source)

        db.rollback()

    with Session(engine) as db:
        assert get_fields(db, source[0]) == []

        assert db.scalar(
            select(SourceObject)
            .where(SourceObject.data_source_id == source[0])
        ) is None

        assert db.scalar(
            select(Scan)
            .where(Scan.data_source_id == source[0])
        ) is None


def test_uncommitted_scan_not_visible_to_other_session(engine, source):
    with Session(engine) as writer:
        scan_id = discover(writer, source).id

        with Session(engine) as reader:
            assert reader.get(Scan, scan_id) is None

        writer.commit()

    with Session(engine) as reader:
        assert reader.get(Scan, scan_id).status == "completed"


def test_source_lock_blocks_competing_registration_lock(engine, source):
    with Session(engine) as discovery:
        discover(discovery, source)

        with Session(engine) as competing:
            with pytest.raises(DBAPIError) as error:
                competing.scalar(
                    select(DataSource)
                    .where(DataSource.id == source[0])
                    .with_for_update(nowait=True)
                )

            assert error.value.orig.sqlstate == "55P03"
            competing.rollback()

        discovery.rollback()

    with Session(engine) as competing:
        assert competing.scalar(
            select(DataSource)
            .where(DataSource.id == source[0])
            .with_for_update(nowait=True)
        ) is not None

        competing.rollback()


def test_malformed_rescan_preserves_previous_results(engine, source):
    with Session(engine) as db:
        first_id = discover(db, source).id
        db.commit()

    source[1].write_text("id,name\n1\n", encoding="utf-8")

    with Session(engine) as db:
        with pytest.raises(service.TrustedFileDiscoveryError):
            discover(db, source)

        db.rollback()

    with Session(engine) as db:
        assert db.get(Scan, first_id).status == "completed"
        assert len(get_fields(db, source[0])) == 2
        assert len(get_profiles(db, first_id)) == 2
