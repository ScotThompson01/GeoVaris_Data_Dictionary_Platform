"""Disposable PostgreSQL orchestration transaction integration tests.

The source measurement and connection/account authorization boundaries
are simulated. Application metadata transactions, request authorization,
workload admission, persistence, and capacity locking are real.

These tests do not establish full TLS runtime acceptance.
"""

import os
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base
from app.models.client import Client
from app.models.project import Project
from app.models.user import User
from app.models.auth_session import AuthSession
from app.models.project_access import ProjectAccess
from app.models.data_source import DataSource
from app.models.source_object import SourceObject
from app.models.data_field import DataField
from app.models.scan import Scan
from app.models.profiling_result import ProfilingResult
from app.models.postgresql_profiling_workload import (
    PostgreSQLProfilingWorkload,
)
from app.models.data_quality_execution_capacity_control import (
    DataQualityExecutionCapacityControl,
)
from app.profiling.database_profile import DatabaseFieldProfile
from app.services import postgresql_profiling_orchestration as service
from app.services.postgresql_profiling_workload_admission import (
    stage_postgresql_profiling_workload,
)
from app.services.data_quality_execution_admission_capacity import (
    require_locked_execution_capacity,
)


@pytest.fixture(scope="module")
def engine():
    if os.getenv("GEOVARIS_1561_DISPOSABLE_TEST") != "YES":
        pytest.skip("Explicit 1561 disposable test opt-in required.")

    url = make_url(os.environ["DATABASE_URL"])

    assert url.drivername == "postgresql+psycopg"
    assert url.host == "migration_test_db"
    assert url.port == 5432
    assert url.database == "geovaris_phase5e_migration_test"
    assert url.username == "geovaris_migration_test"
    assert url.password
    assert not url.query

    db_engine = create_engine(
        url,
        pool_pre_ping=True,
        connect_args={
            "options": (
                "-c statement_timeout=20000 "
                "-c lock_timeout=10000"
            )
        },
    )

    try:
        with db_engine.connect() as connection:
            assert connection.execute(
                text("SELECT current_database(), current_user")
            ).one() == (
                url.database,
                url.username,
            )

            assert connection.scalar(
                text("SELECT version_num FROM alembic_version")
            ) == "0032"

            assert connection.get_isolation_level() == (
                "READ COMMITTED"
            )

        yield db_engine
    finally:
        db_engine.dispose()


@pytest.fixture(scope="module")
def seed(engine):
    ids = SimpleNamespace(
        client=uuid4(),
        project=uuid4(),
        actor=uuid4(),
        source=uuid4(),
        obj=uuid4(),
        fields=[uuid4() for _ in range(6)],
        scans=[uuid4() for _ in range(6)],
    )

    with Session(engine) as db:
        db.add(Client(
            id=ids.client,
            name="1561 synthetic client",
        ))
        db.flush()

        db.add(Project(
            id=ids.project,
            client_id=ids.client,
            name="1561 synthetic project",
        ))
        db.flush()

        db.add(User(
            id=ids.actor,
            username=f"synthetic_{ids.actor.hex}",
            password_hash="!synthetic-no-login!",
            is_active=True,
            is_installation_admin=False,
        ))
        db.flush()

        db.add(AuthSession(
            id=uuid4(),
            user_id=ids.actor,
            token_hash=sha256(
                ids.actor.hex.encode("utf-8")
            ).hexdigest(),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ))

        db.add(ProjectAccess(
            id=uuid4(),
            user_id=ids.actor,
            project_id=ids.project,
            can_execute_dq_rules=True,
        ))
        db.flush()

        db.add(DataSource(
            id=ids.source,
            project_id=ids.project,
            name="1561 synthetic source",
            source_type="postgresql",
            connection_mode="database",
            is_active=True,
        ))
        db.flush()

        db.add(SourceObject(
            id=ids.obj,
            data_source_id=ids.source,
            object_type="table",
            schema_name="synthetic",
            object_name="customers",
        ))
        db.flush()

        for i in range(6):
            db.add(DataField(
                id=ids.fields[i],
                source_object_id=ids.obj,
                field_name=f"value_{i}",
                ordinal_position=i + 1,
            ))

            db.add(Scan(
                id=ids.scans[i],
                data_source_id=ids.source,
                scan_type="basic_profile",
                status="running",
            ))

        db.add(DataQualityExecutionCapacityControl(
            id=uuid4(),
            scope_type="installation",
            max_concurrent=1,
        ))

        db.add(DataQualityExecutionCapacityControl(
            id=uuid4(),
            scope_type="source",
            data_source_id=ids.source,
            max_concurrent=1,
        ))

        db.commit()

    return ids


def args(seed, index):
    return dict(
        user_id=seed.actor,
        data_source_id=seed.source,
        scan_id=seed.scans[index],
        data_field_id=seed.fields[index],
    )


@pytest.fixture
def configured(monkeypatch, engine):
    monkeypatch.setattr(
        service.settings,
        "postgresql_profiling_execution_enabled",
        True,
    )

    monkeypatch.setattr(
        service.settings,
        "dq_execution_admission_enabled",
        True,
    )

    monkeypatch.setattr(
        service.settings,
        "dq_execution_max_concurrent",
        1,
    )

    monkeypatch.setattr(
        service,
        "SessionLocal",
        lambda: Session(engine),
    )

    snapshot = SimpleNamespace(
        config=object(),
        tls_binding=object(),
    )

    monkeypatch.setattr(
        service,
        "authorize_postgresql_profiling_connection",
        lambda **kw: snapshot,
    )

    monkeypatch.setattr(
        service,
        "revalidate_postgresql_profiling_connection",
        lambda **kw: None,
    )

    monkeypatch.setattr(
        service,
        "require_postgresql_profiling_account_approval",
        lambda **kw: object(),
    )

    monkeypatch.setattr(
        service,
        "prepare_postgresql_profiling_credentials",
        lambda **kw: kw["password"],
    )


def get_workload(db, scan_id):
    return db.scalar(
        select(PostgreSQLProfilingWorkload).where(
            PostgreSQLProfilingWorkload.scan_id == scan_id
        )
    )


def test_success_commits_result_and_release(
    engine, seed, configured, monkeypatch
):
    def measure(**kw):
        # Independent connection must see committed admission
        # before the simulated source measurement.
        with Session(engine) as observer:
            workload = get_workload(observer, seed.scans[0])

            assert workload is not None
            assert workload.ownership_state == "reserved"

            assert observer.scalar(
                select(ProfilingResult.id).where(
                    ProfilingResult.scan_id == seed.scans[0]
                )
            ) is None

        assert kw["include_distinct"] is False
        assert kw["statement_timeout_ms"] == 30000

        return DatabaseFieldProfile(
            schema_name=kw["schema_name"],
            object_name=kw["object_name"],
            field_name=kw["field_name"],
            row_count=10,
            null_count=2,
        )

    monkeypatch.setattr(
        service, "profile_postgresql_field", measure
    )

    result_id = service.execute_basic_postgresql_profiling(
        **args(seed, 0),
        username="approved_reader",
        password=SecretStr("synthetic-only"),
        session_token=SecretStr(seed.actor.hex),
    )

    with Session(engine) as observer:
        result = observer.get(ProfilingResult, result_id)
        workload = get_workload(observer, seed.scans[0])

        assert result.row_count == 10
        assert result.null_count == 2
        assert workload.ownership_state == "released"
        assert workload.released_at is not None

        assert workload.release_evidence_reference == (
            f"profiling_result:{result_id}"
        )

        assert observer.get(
            Scan, seed.scans[0]
        ).status == "running"


def test_duplicate_completed_workload_is_rejected(
    engine, seed, configured, monkeypatch
):
    def unexpected_measure(**kw):
        pytest.fail("Duplicate request reached measurement.")

    monkeypatch.setattr(
        service,
        "profile_postgresql_field",
        unexpected_measure,
    )

    with pytest.raises(
        service.PostgreSQLProfilingOrchestrationError,
        match="admission failed",
    ):
        service.execute_basic_postgresql_profiling(
            **args(seed, 0),
            username="approved_reader",
            password=SecretStr("synthetic-only"),
        session_token=SecretStr(seed.actor.hex),
        )


def test_shared_capacity_rejects_repeatable_read(
    engine, seed
):
    isolated = engine.execution_options(
        isolation_level="REPEATABLE READ"
    )

    with Session(isolated) as db:
        with pytest.raises(
            ValueError, match="READ COMMITTED"
        ):
            require_locked_execution_capacity(
                db,
                data_source_id=seed.source,
                installation_limit=1,
            )


def test_actual_capacity_lock_contention(
    engine, seed, configured
):
    first_reserved = Event()
    competitor_ready = Event()
    release_first = Event()

    pids = {}

    def first():
        with Session(engine) as db:
            pids["first"] = db.scalar(
                text("SELECT pg_backend_pid()")
            )

            stage_postgresql_profiling_workload(
                db=db,
                **args(seed, 1),
            )

            first_reserved.set()

            assert release_first.wait(12)

            # Rollback deliberately frees this test reservation.
            db.rollback()

    def second():
        assert first_reserved.wait(8)

        with Session(engine) as db:
            pids["second"] = db.scalar(
                text("SELECT pg_backend_pid()")
            )

            competitor_ready.set()

            stage_postgresql_profiling_workload(
                db=db,
                **args(seed, 2),
            )

            db.rollback()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(first)
        b = pool.submit(second)

        try:
            assert competitor_ready.wait(8)

            blocked = False
            deadline = time.monotonic() + 5

            with engine.connect() as observer:
                while time.monotonic() < deadline:
                    blockers = observer.scalar(
                        text("SELECT pg_blocking_pids(:pid)"),
                        {"pid": pids["second"]},
                    )

                    if pids["first"] in blockers:
                        blocked = True
                        break

                    time.sleep(0.05)

            assert blocked, (
                "Actual PostgreSQL lock contention not observed."
            )
        finally:
            release_first.set()

        a.result(timeout=15)
        b.result(timeout=15)

    with Session(engine) as observer:
        assert get_workload(observer, seed.scans[1]) is None
        assert get_workload(observer, seed.scans[2]) is None


def test_measurement_failure_retains_capacity(
    engine, seed, configured, monkeypatch
):
    def fail_measurement(**kw):
        raise ConnectionError(
            "Synthetic uncertain source termination."
        )

    monkeypatch.setattr(
        service,
        "profile_postgresql_field",
        fail_measurement,
    )

    with pytest.raises(
        service.PostgreSQLProfilingOrchestrationError,
        match="outcome requires investigation",
    ):
        service.execute_basic_postgresql_profiling(
            **args(seed, 3),
            username="approved_reader",
            password=SecretStr("synthetic-only"),
        session_token=SecretStr(seed.actor.hex),
        )

    with Session(engine) as observer:
        workload = get_workload(observer, seed.scans[3])

        assert workload.ownership_state == "reserved"
        assert workload.released_at is None

        assert observer.scalar(
            select(ProfilingResult.id).where(
                ProfilingResult.scan_id == seed.scans[3]
            )
        ) is None

        with pytest.raises(ValueError, match="capacity is exhausted"):
            require_locked_execution_capacity(
                observer,
                data_source_id=seed.source,
                installation_limit=1,
            )


def test_uncertain_workload_blocks_new_admission(
    engine, seed, configured, monkeypatch
):
    def unexpected_measure(**kw):
        pytest.fail("Capacity denial reached source measurement.")

    monkeypatch.setattr(
        service,
        "profile_postgresql_field",
        unexpected_measure,
    )

    with pytest.raises(
        service.PostgreSQLProfilingOrchestrationError,
        match="admission failed",
    ):
        service.execute_basic_postgresql_profiling(
            **args(seed, 4),
            username="approved_reader",
            password=SecretStr("synthetic-only"),
        session_token=SecretStr(seed.actor.hex),
        )

    with Session(engine) as observer:
        assert get_workload(observer, seed.scans[4]) is None
