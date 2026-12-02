"""Disposable PostgreSQL TLS recovery integration coverage.

Requires an isolated migration-test database, synthetic source,
approved test CA and explicit integration opt-in.

Never execute against a client or production database.
"""

import os
import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("GEOVARIS_1562_TLS_TEST") != "YES"
    or os.environ.get("GEOVARIS_1561_DISPOSABLE_TEST") != "YES",
    reason="Requires explicitly enabled disposable TLS infrastructure.",
)

import os
import socket
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from tests.test_postgresql_profiling_orchestration_integration import (
    engine,
    seed,
    args,
    get_workload,
)

from app.models.auth_session import AuthSession
from app.models.project_access import ProjectAccess
from app.models.postgresql_connection_identity import (
    PostgreSQLConnectionIdentity,
)
from app.models.profiling_result import ProfilingResult
from app.models.user import User

from app.services import postgresql_profiling_orchestration as service
from app.services.postgresql_profiling_account_management import (
    create_postgresql_profiling_account_approval,
)
from app.services.auth_sessions import revoke_auth_session


@pytest.fixture
def tls_config(monkeypatch, engine, seed):
    assert os.environ["GEOVARIS_1562_TLS_TEST"] == "YES"

    host = "geovaris-tls-source"
    ca = "/validation/ca.crt"
    ip = socket.gethostbyname(host)

    settings = service.settings

    monkeypatch.setattr(
        settings, "postgresql_profiling_execution_enabled", True
    )
    monkeypatch.setattr(
        settings, "dq_execution_admission_enabled", True
    )
    monkeypatch.setattr(
        settings, "dq_execution_max_concurrent", 1
    )
    monkeypatch.setattr(
        settings, "postgresql_verification_enabled", True
    )
    monkeypatch.setattr(
        settings,
        "postgresql_verification_allowed_destinations",
        host + ":5432",
    )
    monkeypatch.setattr(
        settings,
        "postgresql_verification_allowed_ip_networks",
        ip + "/32",
    )
    monkeypatch.setattr(
        settings, "postgresql_verification_ssl_root_cert", ca
    )
    monkeypatch.setattr(
        service, "SessionLocal", lambda: Session(engine)
    )

    password = os.environ["GEOVARIS_1562_SOURCE_PASSWORD"]

    options = dict(
        host=host,
        hostaddr=ip,
        port=5432,
        dbname="geovaris_tls_source",
        user="geovaris_tls_reader",
        password=password,
        sslmode="verify-full",
        sslrootcert=ca,
        gssencmode="disable",
        connect_timeout=5,
    )

    # Independently establish real TLS and least privilege.
    with psycopg.connect(**options) as connection:
        assert connection.pgconn.ssl_in_use

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT ssl FROM pg_stat_ssl "
                "WHERE pid = pg_backend_pid()"
            )
            assert cursor.fetchone() == (True,)

            cursor.execute(
                "SELECT count(*) FROM synthetic.customers"
            )
            assert cursor.fetchone() == (10,)

            cursor.execute(
                "SELECT has_table_privilege("
                "current_user, 'synthetic.customers', 'INSERT')"
            )
            assert cursor.fetchone() == (False,)

            cursor.execute(
                "SELECT has_table_privilege("
                "current_user, 'synthetic.customers', 'UPDATE')"
            )
            assert cursor.fetchone() == (False,)

    with Session(engine) as db:
        grant = db.scalar(
            select(ProjectAccess).where(
                ProjectAccess.user_id == seed.actor,
                ProjectAccess.project_id == seed.project,
            )
        )

        grant.can_manage_postgresql_profiling_accounts = True

        db.add(PostgreSQLConnectionIdentity(
            data_source_id=seed.source,
            host=host,
            port=5432,
            database_name="geovaris_tls_source",
            connection_revision=1,
            is_verified=True,
            verified_at=datetime.now(timezone.utc),
            verified_ca_sha256=sha256(
                Path(ca).read_bytes()
            ).hexdigest(),
        ))

        db.commit()

    with Session(engine) as db:
        approval = create_postgresql_profiling_account_approval(
            db=db,
            actor_user_id=seed.actor,
            project_id=seed.project,
            data_source_id=seed.source,
            expected_connection_revision=1,
            username="geovaris_tls_reader",
        )

        db.commit()

    return options

import json
import time
from uuid import uuid4

from app.models.postgresql_profiling_session_evidence import (
    PostgreSQLProfilingSessionEvidence,
)
from app.models.data_quality_workload_resolution_grant import (
    DataQualityWorkloadResolutionGrant,
)
from app.services import (
    postgresql_profiling_administrative_recovery as recovery,
)


def test_real_recovery_lifecycle(
    engine, seed, tls_config, monkeypatch
):
    options = tls_config
    token = SecretStr(seed.actor.hex)
    password = SecretStr(options["password"])

    monkeypatch.setattr(
        recovery, "SessionLocal", lambda: Session(engine)
    )

    def execute(index):
        return service.execute_basic_postgresql_profiling(
            **args(seed, index),
            username="geovaris_tls_reader",
            password=password,
            session_token=token,
        )

    def recover(workload_id):
        return recovery.recover_postgresql_profiling_workload(
            workload_id=workload_id,
            data_source_id=seed.source,
            user_id=seed.actor,
            session_token=token,
            password=password,
        )

    def wait_for_termination(pid):
        for _ in range(50):
            with engine.connect() as connection:
                active = connection.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 "
                        "FROM pg_stat_activity WHERE pid=:pid)"
                    ),
                    {"pid": pid},
                )
            if not active:
                return
            time.sleep(0.1)

        pytest.fail("Source session remained active.")

    # Successful protected measurement.

    result_id = execute(0)

    with Session(engine) as db:
        workload = get_workload(db, seed.scans[0])

        evidence = db.get(
            PostgreSQLProfilingSessionEvidence, workload.id
        )

        assert evidence is not None
        assert workload.ownership_state == "released"

        result = db.get(ProfilingResult, result_id)

        assert result.row_count == 10
        assert result.null_count == 2

        success_pid = evidence.backend_pid

    wait_for_termination(success_pid)

    print("PASS: TLS capture and successful release.")

    # Force a result-persistence rollback.

    original = service.persist_postgresql_field_profile

    def fail_persistence(**kwargs):
        original(**kwargs)
        raise RuntimeError("Synthetic post-flush failure.")

    with monkeypatch.context() as patch:
        patch.setattr(
            service,
            "persist_postgresql_field_profile",
            fail_persistence,
        )

        with pytest.raises(
            service.PostgreSQLProfilingOrchestrationError
        ):
            execute(1)

    with Session(engine) as db:
        workload = get_workload(db, seed.scans[1])

        evidence = db.get(
            PostgreSQLProfilingSessionEvidence, workload.id
        )

        assert workload.ownership_state == "reserved"
        assert evidence is not None

        assert db.scalar(
            select(ProfilingResult.id).where(
                ProfilingResult.scan_id == seed.scans[1]
            )
        ) is None

        failed_id = workload.id
        failed_pid = evidence.backend_pid

    wait_for_termination(failed_pid)

    print("PASS: Evidence survived measurement rollback.")

    # Uncertain workload retains shared capacity.

    with pytest.raises(
        service.PostgreSQLProfilingOrchestrationError
    ):
        execute(2)

    # Ordinary actor cannot recover the workload.

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recover(failed_id)

    grant_id = uuid4()

    with Session(engine) as db:
        db.get(User, seed.actor).is_installation_admin = True

        db.add(DataQualityWorkloadResolutionGrant(
            id=grant_id,
            project_id=seed.project,
            user_id=seed.actor,
            granted_by_user_id=seed.actor,
            revoked_at=datetime.now(timezone.utc),
        ))

        db.commit()

    # Administrator with revoked grant is denied.

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recover(failed_id)

    with Session(engine) as db:
        assert db.get(
            DataQualityWorkloadResolutionGrant, grant_id
        ).revoked_at is not None

        assert get_workload(
            db, seed.scans[1]
        ).ownership_state == "reserved"

        # Synthetic fixture setup only.
        db.get(
            DataQualityWorkloadResolutionGrant, grant_id
        ).revoked_at = None

        db.commit()

    print("PASS: Ordinary actor and revoked grant denied.")

    # Verify atomic recovery rollback.

    original_release = recovery._release_verified_workload

    def fail_release(**kwargs):
        original_release(**kwargs)
        raise RuntimeError("Synthetic recovery rollback.")

    with monkeypatch.context() as patch:
        patch.setattr(
            recovery,
            "_release_verified_workload",
            fail_release,
        )

        with pytest.raises(
            recovery.PostgreSQLProfilingRecoveryError
        ):
            recover(failed_id)

    with Session(engine) as db:
        workload = get_workload(db, seed.scans[1])

        assert workload.ownership_state == "reserved"
        assert workload.release_evidence_reference is None

    print("PASS: Recovery rollback retained capacity.")

    # Independently verify termination and release.

    assert recover(failed_id) == failed_id

    with Session(engine) as db:
        workload = get_workload(db, seed.scans[1])

        assert workload.ownership_state == "released"

        audit = json.loads(
            workload.release_evidence_reference
        )

        assert audit["actor_id"] == str(seed.actor)
        assert audit["resolution_grant_id"] == str(grant_id)
        assert audit["workload_id"] == str(failed_id)
        assert audit["backend_pid"] == failed_pid
        assert audit["type"] == "verified_source_termination"

    print("PASS: Verified termination and audited release.")

    # Duplicate recovery is prohibited.

    with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
        recover(failed_id)

    print("PASS: Duplicate recovery denied.")

    # Released capacity supports a subsequent measurement.

    assert execute(2) is not None

    print("PASS: Subsequent profiling admitted.")

    # Exercise actual source-session termination verifier.

    from app.services.postgresql_profiling_session_capture import (
        _require_identity,
    )
    from app.services.postgresql_profiling_connection_authorization import (
        authorize_postgresql_profiling_connection,
    )
    from types import SimpleNamespace

    with Session(engine) as db:
        snapshot = authorize_postgresql_profiling_connection(
            db=db,
            data_source_id=seed.source,
            username="geovaris_tls_reader",
        )

    with psycopg.connect(**options) as connection:
        identity = _require_identity(connection, snapshot)
        evidence = SimpleNamespace(**identity)

        with pytest.raises(recovery.PostgreSQLProfilingRecoveryError):
            recovery._verify_termination(
                evidence=evidence,
                snapshot=snapshot,
                password=password,
            )

    wait_for_termination(evidence.backend_pid)

    verified_at = recovery._verify_termination(
        evidence=evidence,
        snapshot=snapshot,
        password=password,
    )

    assert verified_at.tzinfo is not None

    print("PASS: Live session denied; closed session verified.")

    # Confirm synthetic source data remains unchanged.

    with psycopg.connect(**options) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*), "
                "count(*) FILTER (WHERE value_0 IS NULL) "
                "FROM synthetic.customers"
            )

            assert cursor.fetchone() == (10, 2)

    print("PASS: Synthetic source data unchanged.")
