"""Offline aggregation, SQL selection and API authorization tests."""

import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.api.dependencies.auth import require_authenticated_session
from app.api.routes.data_quality_scoring import router
from app.db.session import get_db
from app.services.data_quality_score_aggregation import (
    FieldScope,
    RuleEvidence,
    build_project_scores,
    load_project_scores,
)
from app.services.data_quality_scoring import RuleMeasurement


SERVICE = "app.services.data_quality_score_aggregation"
ROUTE = "app.api.routes.data_quality_scoring"


def field(**changes):
    value = FieldScope(
        field_id=uuid4(),
        field_name="latitude",
        object_id=uuid4(),
        object_name="locations",
        source_id=uuid4(),
        source_name="synthetic",
        department="Operations",
        is_cde=True,
    )
    return replace(value, **changes)


def evidence(scope, passing=90, **changes):
    measurement = RuleMeasurement(
        rule_id=uuid4(),
        version_id=uuid4(),
        execution_id=uuid4(),
        status="succeeded",
        total_count=100,
        passing_count=passing,
        violation_count=100-passing,
    )

    value = RuleEvidence(
        field_id=scope.field_id,
        rule_name="Latitude range",
        measurement=measurement,
        expected_min=Decimal("-90"),
        expected_max=Decimal("90"),
        null_allowed=False,
    )
    return replace(value, **changes)


def unmeasured(item):
    return replace(
        item,
        measurement=RuleMeasurement(
            rule_id=item.measurement.rule_id,
            version_id=item.measurement.version_id,
        ),
    )


class AggregationTests(unittest.TestCase):

    def test_project_score(self):
        f = field()
        result = build_project_scores(
            uuid4(), [f], [evidence(f)]
        )
        self.assertEqual(result.project.score, Decimal("90.00"))
        self.assertEqual(result.project.field_count, 1)
        self.assertEqual(result.project.measured_field_count, 1)

    def test_all_group_levels(self):
        f = field()
        result = build_project_scores(
            uuid4(), [f], [evidence(f)]
        )

        for group in (
            result.fields[0],
            result.source_objects[0],
            result.data_sources[0],
            result.departments[0],
            result.cde,
        ):
            self.assertEqual(group.score, Decimal("90.00"))

    def test_multiple_rules_per_field(self):
        f = field()
        result = build_project_scores(
            uuid4(),
            [f],
            [evidence(f, 80), evidence(f, 100)],
        )
        self.assertEqual(result.project.score, Decimal("90.00"))
        self.assertEqual(result.project.applicable_rule_count, 2)
        self.assertEqual(result.project.field_count, 1)

    def test_direct_rule_aggregation(self):
        first = field()
        second = field()
        result = build_project_scores(
            uuid4(),
            [first, second],
            [
                evidence(first, 100),
                evidence(first, 100),
                evidence(second, 0),
            ],
        )
        self.assertEqual(result.project.score, Decimal("66.67"))

    def test_unmeasured_rule_coverage(self):
        f = field()
        result = build_project_scores(
            uuid4(),
            [f],
            [evidence(f), unmeasured(evidence(f))],
        )
        self.assertEqual(result.project.coverage, Decimal("50.00"))
        self.assertEqual(result.project.score, Decimal("90.00"))

    def test_field_without_rules_is_visible(self):
        first = field()
        second = field()
        result = build_project_scores(
            uuid4(), [first, second], [evidence(first)]
        )
        self.assertEqual(result.project.field_count, 2)
        self.assertEqual(result.project.measured_field_count, 1)

        missing = next(
            group for group in result.fields
            if group.group_id == str(second.field_id)
        )
        self.assertIsNone(missing.score)
        self.assertIsNone(missing.coverage)

    def test_cde_subset(self):
        first = field()
        second = field(is_cde=False)
        result = build_project_scores(
            uuid4(),
            [first, second],
            [evidence(first, 80), evidence(second, 100)],
        )
        self.assertEqual(result.cde.score, Decimal("80.00"))
        self.assertEqual(result.project.score, Decimal("90.00"))

    def test_unassigned_department(self):
        f = field(department=None)
        result = build_project_scores(
            uuid4(), [f], [evidence(f)]
        )
        self.assertIsNone(result.departments[0].group_id)
        self.assertEqual(result.departments[0].label, "Unassigned")

    def test_department_name_not_missing_department(self):
        first = field(department=None)
        second = field(department="Unassigned")
        result = build_project_scores(
            uuid4(), [first, second], []
        )
        self.assertEqual(len(result.departments), 2)

    def test_department_grouping(self):
        first = field()
        second = field(department="Finance")
        result = build_project_scores(
            uuid4(),
            [first, second],
            [evidence(first, 80), evidence(second, 100)],
        )
        groups = {
            group.label: group.score
            for group in result.departments
        }
        self.assertEqual(groups["Operations"], Decimal("80.00"))
        self.assertEqual(groups["Finance"], Decimal("100.00"))

    def test_object_identity_not_name(self):
        first = field()
        second = field()
        result = build_project_scores(
            uuid4(), [first, second], []
        )
        self.assertEqual(len(result.source_objects), 2)

    def test_shared_object(self):
        first = field()
        second = replace(first, field_id=uuid4())
        result = build_project_scores(
            uuid4(), [first, second], []
        )
        self.assertEqual(len(result.source_objects), 1)
        self.assertEqual(result.source_objects[0].field_count, 2)

    def test_empty_project(self):
        result = build_project_scores(uuid4(), [], [])
        self.assertIsNone(result.project.score)
        self.assertIsNone(result.project.coverage)
        self.assertEqual(result.fields, [])

    def test_duplicate_fields_rejected(self):
        f = field()
        with self.assertRaises(ValueError):
            build_project_scores(uuid4(), [f, f], [])

    def test_outside_scope_evidence_rejected(self):
        with self.assertRaises(ValueError):
            build_project_scores(
                uuid4(), [field()], [evidence(field())]
            )

    def test_duplicate_rule_rejected(self):
        f = field()
        item = evidence(f)
        with self.assertRaises(ValueError):
            build_project_scores(uuid4(), [f], [item, item])

    def test_dimensions(self):
        f = field()
        result = build_project_scores(
            uuid4(), [f], [evidence(f)]
        )
        self.assertEqual(len(result.dimensions), 6)
        self.assertEqual(
            result.dimensions["validity"].score,
            Decimal("90.00"),
        )
        self.assertIsNone(result.dimensions["accuracy"].score)

    def test_expected_standard_and_observed_counts(self):
        f = field()
        result = build_project_scores(
            uuid4(), [f], [evidence(f)]
        )
        detail = result.rules[0]
        self.assertEqual(detail.expected_min, Decimal("-90"))
        self.assertEqual(detail.expected_max, Decimal("90"))
        self.assertEqual(detail.violation_count, 10)

    def test_failed_attempt_counts_hidden(self):
        f = field()
        item = evidence(f)
        item = replace(
            item,
            measurement=replace(item.measurement, status="failed"),
        )
        result = build_project_scores(uuid4(), [f], [item])
        self.assertIsNone(result.rules[0].score)
        self.assertIsNone(result.rules[0].total_count)
        self.assertEqual(result.rules[0].reason, "execution_failed")

    def test_execution_provenance(self):
        f = field()
        now = datetime.now(timezone.utc)
        item = replace(
            evidence(f),
            execution_created_at=now,
            execution_completed_at=now,
        )
        result = build_project_scores(uuid4(), [f], [item])
        self.assertEqual(
            result.rules[0].execution_id,
            item.measurement.execution_id,
        )
        self.assertEqual(result.rules[0].execution_completed_at, now)


class QueryTests(unittest.TestCase):

    @patch(SERVICE + ".require_project_access")
    def test_authorization_before_query(self, authorize):
        db = MagicMock()
        authorize.side_effect = HTTPException(status_code=404)

        with self.assertRaises(HTTPException):
            load_project_scores(
                db,
                project_id=uuid4(),
                actor_user_id=uuid4(),
            )

        db.execute.assert_not_called()
        db.commit.assert_not_called()

    @patch(SERVICE + ".require_project_access")
    def test_queries_scoped_and_read_only(self, authorize):
        db = MagicMock()
        db.execute.side_effect = [[], []]
        project_id = uuid4()
        user_id = uuid4()

        result = load_project_scores(
            db,
            project_id=project_id,
            actor_user_id=user_id,
        )

        authorize.assert_called_once_with(
            db, user_id=user_id, project_id=project_id
        )
        self.assertEqual(db.execute.call_count, 2)
        self.assertIsNone(result.project.score)

        for call in db.execute.call_args_list:
            statement = call.args[0]
            compiled = statement.compile(
                dialect=postgresql.dialect()
            )
            sql = str(compiled).lower()

            self.assertTrue(sql.startswith("select"))
            self.assertIn("data_sources.project_id", sql)
            self.assertIn(project_id, compiled.params.values())

        db.add.assert_not_called()
        db.flush.assert_not_called()
        db.commit.assert_not_called()
        db.delete.assert_not_called()

    @patch(SERVICE + ".require_project_access")
    def test_current_version_and_latest_attempt_sql(self, authorize):
        db = MagicMock()
        db.execute.side_effect = [[], []]

        load_project_scores(
            db,
            project_id=uuid4(),
            actor_user_id=uuid4(),
        )

        compiled = db.execute.call_args_list[1].args[0].compile(
            dialect=postgresql.dialect()
        )
        sql = str(compiled).lower()

        self.assertIn("row_number() over", sql)
        self.assertIn("active_version_id", sql)
        self.assertIn("data_quality_rule_executions.project_id", sql)
        self.assertIn("data_quality_rule_executions.created_at desc", sql)
        self.assertIn("data_quality_rule_executions.id desc", sql)
        self.assertIn("left outer join", sql)
        self.assertIn("attempt_rank", sql)
        self.assertIn("approved", compiled.params.values())
        self.assertIn("active", compiled.params.values())

        # No filter that silently selects only successful attempts.
        self.assertNotIn("succeeded", compiled.params.values())

    @patch(SERVICE + ".require_project_access")
    def test_query_rows_adapted_to_score(self, authorize):
        db = MagicMock()
        f = field()
        item = evidence(f)
        m = item.measurement

        db.execute.side_effect = [
            [SimpleNamespace(
                field_id=f.field_id,
                field_name=f.field_name,
                object_id=f.object_id,
                object_name=f.object_name,
                source_id=f.source_id,
                source_name=f.source_name,
                department=" Operations ",
                is_cde=True,
            )],
            [SimpleNamespace(
                rule_id=m.rule_id,
                version_id=m.version_id,
                data_field_id=f.field_id,
                rule_name=item.rule_name,
                rule_type=m.rule_type,
                quality_dimension=m.quality_dimension,
                min_value=item.expected_min,
                max_value=item.expected_max,
                null_allowed=False,
                execution_id=m.execution_id,
                execution_status=m.status,
                total_count=m.total_count,
                passing_count=m.passing_count,
                violation_count=m.violation_count,
                created_at=None,
                completed_at=None,
            )],
        ]

        result = load_project_scores(
            db,
            project_id=uuid4(),
            actor_user_id=uuid4(),
        )

        self.assertEqual(result.project.score, Decimal("90.00"))
        self.assertEqual(result.departments[0].label, "Operations")


class ApiTests(unittest.TestCase):

    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(
            router, prefix="/api/v1/projects"
        )
        self.project_id = uuid4()
        self.user_id = uuid4()
        self.db = MagicMock()

        self.app.dependency_overrides[get_db] = lambda: self.db

        self.client = TestClient(self.app)
        self.url = (
            f"/api/v1/projects/{self.project_id}/quality-scores"
        )

    def authenticate(self):
        self.app.dependency_overrides[
            require_authenticated_session
        ] = lambda: SimpleNamespace(
            user=SimpleNamespace(id=self.user_id)
        )

    @patch(ROUTE + ".load_project_scores")
    def test_unauthenticated_denied(self, load):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 401)
        load.assert_not_called()

    @patch(ROUTE + ".load_project_scores")
    def test_authorized_response(self, load):
        self.authenticate()
        f = field()

        load.return_value = build_project_scores(
            self.project_id, [f], [evidence(f)]
        )

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Decimal(response.json()["project"]["score"]),
            Decimal("90.00"),
        )
        self.assertEqual(response.headers["cache-control"], "no-store")

        load.assert_called_once_with(
            self.db,
            project_id=self.project_id,
            actor_user_id=self.user_id,
        )

    @patch(ROUTE + ".load_project_scores")
    def test_project_denied(self, load):
        self.authenticate()
        load.side_effect = HTTPException(status_code=404)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    @patch(ROUTE + ".load_project_scores")
    def test_inconsistent_evidence_sanitized(self, load):
        self.authenticate()
        load.side_effect = ValueError("synthetic sensitive detail")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("sensitive", response.text)

    @patch(ROUTE + ".load_project_scores")
    def test_post_not_supported(self, load):
        self.authenticate()
        self.assertEqual(self.client.post(self.url).status_code, 405)
        load.assert_not_called()

    @patch(ROUTE + ".load_project_scores")
    def test_invalid_project_id(self, load):
        self.authenticate()
        response = self.client.get(
            "/api/v1/projects/not-a-uuid/quality-scores"
        )
        self.assertEqual(response.status_code, 422)
        load.assert_not_called()


class RegistrationTests(unittest.TestCase):

    def test_application_route_registered_once(self):
        from app.main import app

        path = "/api/v1/projects/{project_id}/quality-scores"

        matches = [
            route for route in app.routes
            if getattr(route, "path", None) == path
        ]

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].methods, {"GET"})
        self.assertIn(path, app.openapi()["paths"])


if __name__ == "__main__":
    unittest.main()
