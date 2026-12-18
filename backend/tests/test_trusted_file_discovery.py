from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from openpyxl import Workbook

from app.models.data_source import DataSource
from app.models.file_source_registration import FileSourceRegistration
from app.models.profiling_result import ProfilingResult
from app.services import trusted_file_discovery as service


@pytest.fixture
def setup(tmp_path, monkeypatch):
    source = DataSource(
        id=uuid4(),
        project_id=uuid4(),
        name="Synthetic source",
        source_type="csv",
        connection_mode="file",
        is_active=True,
    )

    registration = FileSourceRegistration(
        data_source_id=source.id,
        registered_file_name="customers.csv",
        registration_revision=1,
        is_active=True,
    )

    root = tmp_path / str(source.project_id)
    root.mkdir()

    path = root / registration.registered_file_name
    path.write_text("id,name\n1,Alice\n2,Bob\n", encoding="utf-8")

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    db.scalar.return_value = source
    db.get.return_value = registration

    def add(item):
        if item.id is None:
            item.id = uuid4()

    db.add.side_effect = add

    authorize = MagicMock()

    monkeypatch.setattr(
        service, "require_project_access", authorize
    )

    def persist(*, db, data_source, discovered):
        fields = [
            SimpleNamespace(
                id=uuid4(),
                field_name=field.field_name,
            )
            for field in discovered.fields
        ]

        db.scalars.return_value.all.return_value = fields

        return SimpleNamespace(id=uuid4())

    persistence = MagicMock(side_effect=persist)

    monkeypatch.setattr(
        service, "persist_discovered_object", persistence
    )

    return SimpleNamespace(
        db=db,
        source=source,
        registration=registration,
        path=path,
        root=tmp_path,
        user_id=uuid4(),
        authorize=authorize,
        persistence=persistence,
    )


def run(context):
    return service.stage_trusted_file_discovery(
        context.db,
        user_id=context.user_id,
        data_source_id=context.source.id,
        base_root=context.root,
    )


def profiles(context):
    return [
        call.args[0]
        for call in context.db.add.call_args_list
        if isinstance(call.args[0], ProfilingResult)
    ]


def test_csv_transaction(setup):
    scan = run(setup)

    assert scan.status == "completed"
    assert scan.data_source_id == setup.source.id
    assert len(profiles(setup)) == 2

    assert profiles(setup)[0].row_count == 2
    assert profiles(setup)[0].maximum_value == "2"

    setup.db.commit.assert_not_called()
    setup.db.rollback.assert_not_called()


def test_excel_transaction(setup):
    setup.source.source_type = "excel"
    setup.registration.registered_file_name = "customers.xlsx"

    workbook = Workbook()
    workbook.active.title = "Customers"
    workbook.active.append(["id"])
    workbook.active.append([1])

    other = workbook.create_sheet("Orders")
    other.append(["order_id"])
    other.append([100])

    workbook.save(setup.path.parent / "customers.xlsx")
    workbook.close()

    scan = run(setup)

    assert scan.status == "completed"
    assert setup.persistence.call_count == 2
    assert len(profiles(setup)) == 2
    assert profiles(setup)[1].maximum_value == "100"

    setup.db.commit.assert_not_called()


def test_authorization_before_capture(setup, monkeypatch):
    capture = MagicMock()

    monkeypatch.setattr(
        service, "acquire_verified_file", capture
    )

    setup.authorize.side_effect = HTTPException(
        status_code=404, detail="Not found."
    )

    with pytest.raises(HTTPException):
        run(setup)

    capture.assert_not_called()
    setup.persistence.assert_not_called()
    setup.db.add.assert_not_called()


def test_authorization_rechecked_after_lock(setup):
    run(setup)

    assert setup.authorize.call_count == 2

    statement = setup.db.scalar.call_args_list[1].args[0]

    assert "FOR UPDATE" in str(statement)


@pytest.mark.parametrize("attribute,value", [
    ("is_active", False),
    ("connection_mode", "database"),
    ("source_type", "postgresql"),
])
def test_invalid_source_rejected(setup, attribute, value):
    setattr(setup.source, attribute, value)

    with pytest.raises(service.TrustedFileDiscoveryError):
        run(setup)

    setup.persistence.assert_not_called()


@pytest.mark.parametrize("attribute,value", [
    ("is_active", False),
    ("registration_revision", 0),
    ("registered_file_name", "../customers.csv"),
])
def test_invalid_registration_rejected(setup, attribute, value):
    setattr(setup.registration, attribute, value)

    with pytest.raises(service.TrustedFileDiscoveryError):
        run(setup)

    setup.persistence.assert_not_called()


def test_missing_registration(setup):
    setup.db.get.return_value = None

    with pytest.raises(service.TrustedFileDiscoveryError):
        run(setup)

    setup.persistence.assert_not_called()


def test_missing_source(setup):
    setup.db.scalar.return_value = None

    with pytest.raises(service.TrustedFileDiscoveryError):
        run(setup)

    setup.authorize.assert_not_called()


def test_missing_file(setup):
    setup.path.unlink()

    with pytest.raises(service.TrustedFileDiscoveryError):
        run(setup)

    setup.persistence.assert_not_called()


def test_malformed_file(setup):
    setup.path.write_text("id,name\n1\n", encoding="utf-8")

    with pytest.raises(service.TrustedFileDiscoveryError):
        run(setup)

    setup.persistence.assert_not_called()


def test_registration_revision_change(setup):
    changed = FileSourceRegistration(
        data_source_id=setup.source.id,
        registered_file_name="customers.csv",
        registration_revision=2,
        is_active=True,
    )

    setup.db.get.side_effect = [
        setup.registration, changed
    ]

    with pytest.raises(
        service.TrustedFileDiscoveryError,
        match="Registration changed",
    ):
        run(setup)

    setup.db.commit.assert_not_called()


def test_persistence_failure_is_sanitized(setup):
    setup.persistence.side_effect = RuntimeError(
        "SyntheticSensitiveValue"
    )

    with pytest.raises(
        service.TrustedFileDiscoveryError
    ) as error:
        run(setup)

    assert "SyntheticSensitiveValue" not in str(error.value)
    setup.db.commit.assert_not_called()


def test_missing_persisted_field_rejected(setup):
    setup.persistence.side_effect = None
    setup.persistence.return_value = SimpleNamespace(id=uuid4())

    setup.db.scalars.return_value.all.return_value = []

    with pytest.raises(service.TrustedFileDiscoveryError):
        run(setup)

    setup.db.commit.assert_not_called()


def test_sqlite_locking_not_accepted(setup):
    setup.db.get_bind.return_value.dialect.name = "sqlite"

    with pytest.raises(
        service.TrustedFileDiscoveryError,
        match="PostgreSQL",
    ):
        run(setup)

    setup.db.scalar.assert_not_called()


def test_source_file_unchanged(setup):
    original = setup.path.read_bytes()

    run(setup)

    assert setup.path.read_bytes() == original


def test_source_not_reopened_after_capture(setup, monkeypatch):
    acquire = service.acquire_verified_file

    def capture_then_replace(*args, **kwargs):
        captured = acquire(*args, **kwargs)

        setup.path.write_text(
            "different\n999\n", encoding="utf-8"
        )

        return captured

    monkeypatch.setattr(
        service, "acquire_verified_file", capture_then_replace
    )

    run(setup)

    assert profiles(setup)[0].maximum_value == "2"
