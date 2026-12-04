"""Isolated PostgreSQL scoring acceptance.

Synthetic metadata only. No source connections or rule execution.
"""

import os
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

# Explicit disposable database opt-in required.
pytestmark = pytest.mark.skipif(
    os.environ.get("GEOVARIS_SCORING_DISPOSABLE_TEST") != "1",
    reason="Explicit disposable scoring database opt-in required.",
)
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base

from app.main import app
from app.db.session import get_db
from app.models.client import Client
from app.models.project import Project
from app.models.user import User
from app.models.project_access import ProjectAccess
from app.models.data_source import DataSource
from app.models.source_object import SourceObject
from app.models.data_field import DataField
from app.models.field_governance_metadata import FieldGovernanceMetadata
from app.models.data_quality_rule import DataQualityRule
from app.models.data_quality_rule_version import DataQualityRuleVersion
from app.models.data_quality_rule_execution import DataQualityRuleExecution
from app.services.auth_sessions import create_auth_session
from app.services.data_quality_score_aggregation import load_project_scores


@pytest.fixture(scope="module")
def engine():
    url = make_url(os.environ["DATABASE_URL"])

    assert url.host == "migration_test_db"
    assert url.database == "geovaris_scoring_test"
    assert url.username == "geovaris_scoring_test"

    engine = create_engine(
        url,
        connect_args={
            "options": (
                "-c statement_timeout=20000 "
                "-c lock_timeout=10000"
            )
        },
    )

    try:
        with engine.connect() as connection:
            assert connection.scalar(
                text("SELECT version_num FROM alembic_version")
            ) == "0032"

        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def seed(engine):
    with Session(engine, expire_on_commit=False) as db:
        client = Client(name="Synthetic scoring client")
        db.add(client)
        db.flush()

        project = Project(
            client_id=client.id,
            name="Synthetic scoring project",
        )

        actor = User(
            username=f"scoring_{uuid4().hex}",
            password_hash="!synthetic-no-login!",
            is_active=True,
            is_installation_admin=False,
        )

        outsider = User(
            username=f"outsider_{uuid4().hex}",
            password_hash="!synthetic-no-login!",
            is_active=True,
            is_installation_admin=False,
        )

        db.add_all([project, actor, outsider])
        db.flush()

        db.add(ProjectAccess(
            user_id=actor.id,
            project_id=project.id,
            can_execute_dq_rules=False,
        ))

        source = DataSource(
            project_id=project.id,
            name="Synthetic source",
            source_type="postgresql",
            connection_mode="read_only",
            is_active=True,
        )

        db.add(source)
        db.flush()

        obj = SourceObject(
            data_source_id=source.id,
            object_type="table",
            schema_name="synthetic",
            object_name="locations",
        )

        db.add(obj)
        db.flush()

        field = DataField(
            source_object_id=obj.id,
            field_name="latitude",
            ordinal_position=1,
            native_data_type="numeric",
        )

        db.add(field)
        db.flush()

        db.add(FieldGovernanceMetadata(
            data_field_id=field.id,
            department="Synthetic Operations",
            is_cde=True,
            approval_status="draft",
        ))

        rule_ids = []
        version_ids = []
        now = datetime.now(timezone.utc)

        for index in range(2):
            rule = DataQualityRule(
                data_field_id=field.id,
                rule_name=f"Synthetic range {index}",
                status="draft",
            )

            db.add(rule)
            db.flush()

            version = DataQualityRuleVersion(
                rule_id=rule.id,
                version_number=1,
                rule_type="range",
                quality_dimension="validity",
                min_value=Decimal("-90"),
                max_value=Decimal("90"),
                null_allowed=False,
                status="approved",
                created_by_user_id=actor.id,
            )

            db.add(version)
            db.flush()

            rule.active_version_id = version.id
            rule.status = "active"
            db.flush()

            rule_ids.append(rule.id)
            version_ids.append(version.id)

            if index == 0:
                db.add(DataQualityRuleExecution(
                    project_id=project.id,
                    actor_user_id=actor.id,
                    rule_id=rule.id,
                    version_id=version.id,
                    status="succeeded",
                    total_count=100,
                    passing_count=80,
                    violation_count=20,
                    started_at=now,
                    completed_at=now,
                    created_at=now,
                ))

        db.commit()

        actor_token = create_auth_session(db, actor)
        outsider_token = create_auth_session(db, outsider)

        return {
            "project": project.id,
            "actor": actor.id,
            "outsider": outsider.id,
            "field": field.id,
            "source": source.id,
            "object": obj.id,
            "rules": rule_ids,
            "versions": version_ids,
            "actor_token": actor_token,
            "outsider_token": outsider_token,
        }


def read_scores(engine, seed):
    with Session(engine, autoflush=False) as db:
        db.execute(text("SET TRANSACTION READ ONLY"))

        assert db.scalar(
            text("SHOW transaction_read_only")
        ) == "on"

        return load_project_scores(
            db,
            project_id=seed["project"],
            actor_user_id=seed["actor"],
        )


@pytest.fixture
def http(engine):
    def readonly_db():
        with Session(engine, autoflush=False) as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            yield db

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = readonly_db

    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def endpoint(seed):
    return f"/api/v1/projects/{seed['project']}/quality-scores"


def auth(seed, key="actor_token"):
    return {"Authorization": f"Bearer {seed[key]}"}


def test_measured_score_and_coverage(engine, seed):
    result = read_scores(engine, seed)

    assert result.project.score == Decimal("80")
    assert result.project.coverage == Decimal("50")
    assert result.project.weighted_coverage == Decimal("50")
    assert result.project.applicable_rule_count == 2
    assert result.project.measured_rule_count == 1
    assert result.project.unmeasured_rule_count == 1


def test_rule_evidence(engine, seed):
    result = read_scores(engine, seed)

    rules = {rule.rule_id: rule for rule in result.rules}

    measured = rules[seed["rules"][0]]
    unmeasured = rules[seed["rules"][1]]

    assert measured.score == Decimal("80")
    assert measured.total_count == 100
    assert measured.passing_count == 80
    assert measured.violation_count == 20
    assert measured.expected_min == Decimal("-90")
    assert measured.expected_max == Decimal("90")

    assert unmeasured.score is None
    assert unmeasured.execution_id is None


def test_hierarchy(engine, seed):
    result = read_scores(engine, seed)

    for groups, key in (
        (result.fields, "field"),
        (result.source_objects, "object"),
        (result.data_sources, "source"),
    ):
        group = next(
            item for item in groups
            if item.group_id == str(seed[key])
        )

        assert group.score == Decimal("80")
        assert group.coverage == Decimal("50")


def test_department_and_cde(engine, seed):
    result = read_scores(engine, seed)

    assert result.cde.score == Decimal("80")
    assert result.cde.coverage == Decimal("50")

    department = next(
        item for item in result.departments
        if item.label == "Synthetic Operations"
    )

    assert department.score == Decimal("80")
    assert department.coverage == Decimal("50")


def test_accuracy_not_inferred(engine, seed):
    result = read_scores(engine, seed)

    assert result.dimensions["validity"].score == Decimal("80")
    assert result.dimensions["accuracy"].score is None


def test_unauthorized_project(engine, seed):
    with Session(engine) as db:
        db.execute(text("SET TRANSACTION READ ONLY"))

        with pytest.raises(HTTPException) as error:
            load_project_scores(
                db,
                project_id=seed["project"],
                actor_user_id=seed["outsider"],
            )

        assert error.value.status_code in (403, 404)


def test_missing_project(engine, seed):
    with Session(engine) as db:
        db.execute(text("SET TRANSACTION READ ONLY"))

        with pytest.raises(HTTPException) as error:
            load_project_scores(
                db,
                project_id=uuid4(),
                actor_user_id=seed["actor"],
            )

        assert error.value.status_code == 404


def test_authenticated_http_response(http, seed):
    response = http.get(
        endpoint(seed),
        headers=auth(seed),
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"

    payload = response.json()

    assert payload["project_id"] == str(seed["project"])
    assert Decimal(payload["project"]["score"]) == Decimal("80")
    assert Decimal(payload["project"]["coverage"]) == Decimal("50")
    assert len(payload["dimensions"]) == 6
    assert len(payload["rules"]) == 2


def test_unauthenticated_http_response(http, seed):
    response = http.get(endpoint(seed))

    assert response.status_code == 401


def test_unauthorized_http_response(http, seed):
    response = http.get(
        endpoint(seed),
        headers=auth(seed, "outsider_token"),
    )

    assert response.status_code in (403, 404)


def test_latest_failed_attempt_not_scored(engine, seed):
    # Roll back the additional synthetic execution after this test.
    with Session(engine, autoflush=False) as db:
        db.add(DataQualityRuleExecution(
            project_id=seed["project"],
            actor_user_id=seed["actor"],
            rule_id=seed["rules"][0],
            version_id=seed["versions"][0],
            status="failed",
            error_code="synthetic_failure",
            created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
        ))

        db.flush()

        result = load_project_scores(
            db,
            project_id=seed["project"],
            actor_user_id=seed["actor"],
        )

        assert result.project.score is None
        assert result.project.coverage == Decimal("0")

        failed = next(
            item for item in result.rules
            if item.rule_id == seed["rules"][0]
        )

        assert failed.execution_status == "failed"
        assert failed.score is None
        assert failed.total_count is None

        db.rollback()

    assert read_scores(engine, seed).project.score == Decimal("80")
