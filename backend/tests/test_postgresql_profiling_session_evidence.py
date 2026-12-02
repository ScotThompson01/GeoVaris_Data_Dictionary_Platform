"""Offline persistence contract tests for profiling session evidence."""

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import CheckConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.models.postgresql_profiling_workload import (
    PostgreSQLProfilingWorkload,
)
from app.models.postgresql_profiling_session_evidence import (
    PostgreSQLProfilingSessionEvidence,
)


TABLE = PostgreSQLProfilingSessionEvidence.__table__


def load_migration():
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "0032_create_postgresql_profiling_session_evidence.py"
    )
    spec = importlib.util.spec_from_file_location(
        "profile_session_migration", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_one_session_record_per_workload():
    assert list(TABLE.primary_key.columns.keys()) == ["workload_id"]


def test_workload_foreign_key_restricts_deletion():
    fk = next(iter(TABLE.c.workload_id.foreign_keys))
    assert fk.target_fullname == "postgresql_profiling_workloads.id"
    assert fk.ondelete == "RESTRICT"


def test_all_identity_fields_required():
    assert all(not column.nullable for column in TABLE.columns)


def test_timezone_aware_evidence():
    for name in (
        "backend_started_at",
        "server_started_at",
        "recorded_at",
    ):
        assert TABLE.c[name].type.timezone is True


def test_no_secret_storage_columns():
    assert set(TABLE.columns.keys()) == {
        "workload_id",
        "connection_revision",
        "source_host",
        "source_port",
        "source_database",
        "source_ip",
        "source_username",
        "ca_sha256",
        "server_system_identifier",
        "backend_pid",
        "backend_started_at",
        "server_started_at",
        "recorded_at",
    }


def test_postgresql_ddl_contains_constraints():
    ddl = str(CreateTable(TABLE).compile(
        dialect=postgresql.dialect()
    ))

    for name in (
        "revision", "port", "pid", "ca",
        "server", "destination",
    ):
        assert f"ck_pg_profile_session_{name}" in ddl


def test_migration_revision():
    migration = load_migration()
    assert migration.revision == "0032"
    assert migration.down_revision == "0031"


def test_migration_model_column_and_constraint_parity(monkeypatch):
    migration = load_migration()
    captured = []

    monkeypatch.setattr(
        migration.op,
        "create_table",
        lambda *args: captured.extend(args),
    )

    migration.upgrade()

    assert captured[0] == TABLE.name

    from sqlalchemy import Column

    columns = {
        item.name: item
        for item in captured[1:]
        if isinstance(item, Column)
    }

    assert set(columns) == set(TABLE.columns.keys())

    for name, column in columns.items():
        assert column.nullable == TABLE.c[name].nullable
        assert column.primary_key == TABLE.c[name].primary_key
        assert str(column.type) == str(TABLE.c[name].type)

    def checks(items):
        return {
            item.name: " ".join(str(item.sqltext).split())
            for item in items
            if isinstance(item, CheckConstraint)
        }

    assert checks(captured[1:]) == checks(TABLE.constraints)


@pytest.mark.parametrize("history_exists", [True, False])
def test_downgrade_preserves_history(monkeypatch, history_exists):
    migration = load_migration()
    dropped = []

    class Connection:
        def scalar(self, statement):
            return history_exists

    monkeypatch.setattr(
        migration.op, "get_bind", lambda: Connection()
    )
    monkeypatch.setattr(
        migration.op, "drop_table", dropped.append
    )

    if history_exists:
        with pytest.raises(RuntimeError):
            migration.downgrade()
        assert dropped == []
    else:
        migration.downgrade()
        assert dropped == [TABLE.name]
