"""Project-scoped scoring of persisted aggregate measurements.

This service never connects to client sources, executes rules,
changes execution state or writes metadata.

Authorization is mandatory before metadata is queried.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.models.data_field import DataField
from app.models.data_quality_rule import DataQualityRule
from app.models.data_quality_rule_execution import DataQualityRuleExecution
from app.models.data_quality_rule_version import DataQualityRuleVersion
from app.models.data_source import DataSource
from app.models.field_governance_metadata import FieldGovernanceMetadata
from app.models.source_object import SourceObject
from app.schemas.data_quality_scoring import (
    ProjectQualityScores,
    RuleScoreDetail,
    ScoreGroup,
    ScoreSummary,
)
from app.services.data_quality_scoring import (
    AggregateScore,
    RuleMeasurement,
    SCORING_POLICY_VERSION,
    aggregate_rule_scores,
    calculate_dimension_scores,
    calculate_rule_score,
)
from app.services.project_authorization import require_project_access


@dataclass(frozen=True, slots=True)
class FieldScope:
    field_id: UUID
    field_name: str
    object_id: UUID
    object_name: str
    source_id: UUID
    source_name: str
    department: str | None
    is_cde: bool


@dataclass(frozen=True, slots=True)
class RuleEvidence:
    field_id: UUID
    rule_name: str
    measurement: RuleMeasurement
    expected_min: Decimal
    expected_max: Decimal
    null_allowed: bool
    execution_created_at: datetime | None = None
    execution_completed_at: datetime | None = None


def _summary(result: AggregateScore) -> ScoreSummary:
    return ScoreSummary(
        score=result.score,
        coverage=result.coverage,
        weighted_coverage=result.weighted_coverage,
        applicable_rule_count=result.applicable_rule_count,
        measured_rule_count=result.measured_rule_count,
        unmeasured_rule_count=result.unmeasured_rule_count,
    )


def build_project_scores(
    project_id: UUID,
    fields: list[FieldScope],
    evidence: list[RuleEvidence],
) -> ProjectQualityScores:
    """Build score groups from authorized, normalized metadata."""

    field_map = {field.field_id: field for field in fields}

    if len(field_map) != len(fields):
        raise ValueError("Duplicate field identity.")

    measurements = [item.measurement for item in evidence]

    # Validate uniqueness across the entire project.
    project_result = aggregate_rule_scores(measurements)

    by_field = defaultdict(list)

    for item in evidence:
        if item.field_id not in field_map:
            raise ValueError("Rule evidence is outside field scope.")

        by_field[item.field_id].append(item.measurement)

    def group(group_id, label, members):
        records = [
            measurement
            for field in members
            for measurement in by_field[field.field_id]
        ]

        result = aggregate_rule_scores(records)

        measured_fields = sum(
            any(
                calculate_rule_score(record).ratio is not None
                for record in by_field[field.field_id]
            )
            for field in members
        )

        return ScoreGroup(
            group_id=group_id,
            label=label,
            field_count=len(members),
            measured_field_count=measured_fields,
            **_summary(result).model_dump(),
        )

    def grouped(key_function):
        groups = defaultdict(list)
        labels = {}

        for field in fields:
            key, label = key_function(field)
            groups[key].append(field)
            labels[key] = label

        return [
            group(key, labels[key], groups[key])
            for key in sorted(
                groups,
                key=lambda key: (
                    labels[key].casefold(),
                    key or "",
                ),
            )
        ]

    details = []

    for item in evidence:
        measurement = item.measurement
        result = calculate_rule_score(measurement)

        # Partial counts from unsuccessful attempts are not
        # presented as accepted measurement results.
        succeeded = measurement.status == "succeeded"

        details.append(
            RuleScoreDetail(
                rule_id=measurement.rule_id,
                version_id=measurement.version_id,
                data_field_id=item.field_id,
                rule_name=item.rule_name,
                rule_type=measurement.rule_type,
                quality_dimension=measurement.quality_dimension,
                expected_min=item.expected_min,
                expected_max=item.expected_max,
                null_allowed=item.null_allowed,
                execution_id=measurement.execution_id,
                execution_status=measurement.status,
                execution_created_at=item.execution_created_at,
                execution_completed_at=item.execution_completed_at,
                total_count=(
                    measurement.total_count if succeeded else None
                ),
                passing_count=(
                    measurement.passing_count if succeeded else None
                ),
                violation_count=(
                    measurement.violation_count if succeeded else None
                ),
                score=result.score,
                reason=result.reason,
                weight=measurement.weight,
            )
        )

    project_group = group(str(project_id), "Project", fields)

    # The project aggregation is derived directly from unique rules.
    if project_group.score != project_result.score:
        raise ValueError("Project score reconciliation failed.")

    return ProjectQualityScores(
        project_id=project_id,
        policy_version=SCORING_POLICY_VERSION,
        calculated_at=datetime.now(timezone.utc),
        execution_selection_policy="latest_created_attempt_active_version",
        weighting_policy="equal_rule_weight",
        project=project_group,
        dimensions={
            dimension: _summary(result)
            for dimension, result in
            calculate_dimension_scores(measurements).items()
        },
        fields=grouped(
            lambda field: (
                str(field.field_id),
                field.field_name,
            )
        ),
        source_objects=grouped(
            lambda field: (
                str(field.object_id),
                field.object_name,
            )
        ),
        data_sources=grouped(
            lambda field: (
                str(field.source_id),
                field.source_name,
            )
        ),
        departments=grouped(
            lambda field: (
                field.department,
                field.department or "Unassigned",
            )
        ),
        cde=group(
            "cde",
            "Critical Data Elements",
            [field for field in fields if field.is_cde],
        ),
        rules=sorted(
            details,
            key=lambda item: (
                str(item.data_field_id),
                item.rule_name.casefold(),
                str(item.rule_id),
            ),
        ),
    )


def load_project_scores(
    db: Session,
    *,
    project_id: UUID,
    actor_user_id: UUID,
) -> ProjectQualityScores:
    """Read metadata only after project authorization."""

    require_project_access(
        db,
        user_id=actor_user_id,
        project_id=project_id,
    )

    # Prevent accidental flushing of pending ORM changes.
    with db.no_autoflush:

        field_statement = (
            select(
                DataField.id.label("field_id"),
                DataField.field_name,
                SourceObject.id.label("object_id"),
                SourceObject.object_name,
                DataSource.id.label("source_id"),
                DataSource.name.label("source_name"),
                FieldGovernanceMetadata.department,
                FieldGovernanceMetadata.is_cde,
            )
            .select_from(DataField)
            .join(
                SourceObject,
                SourceObject.id == DataField.source_object_id,
            )
            .join(
                DataSource,
                DataSource.id == SourceObject.data_source_id,
            )
            .outerjoin(
                FieldGovernanceMetadata,
                FieldGovernanceMetadata.data_field_id == DataField.id,
            )
            .where(
                DataSource.project_id == project_id,
                DataSource.is_active.is_(True),
            )
        )

        fields = [
            FieldScope(
                field_id=row.field_id,
                field_name=row.field_name,
                object_id=row.object_id,
                object_name=row.object_name,
                source_id=row.source_id,
                source_name=row.source_name,
                department=(
                    row.department.strip() or None
                    if row.department else None
                ),
                is_cde=bool(row.is_cde),
            )
            for row in db.execute(field_statement)
        ]

        # Rank attempts only within the authorized project and
        # the currently active rule version.
        ranked = (
            select(
                DataQualityRuleExecution.id.label("execution_id"),
                DataQualityRuleExecution.rule_id,
                DataQualityRuleExecution.version_id,
                DataQualityRuleExecution.status.label("execution_status"),
                DataQualityRuleExecution.total_count,
                DataQualityRuleExecution.passing_count,
                DataQualityRuleExecution.violation_count,
                DataQualityRuleExecution.created_at,
                DataQualityRuleExecution.completed_at,
                func.row_number().over(
                    partition_by=(
                        DataQualityRuleExecution.rule_id,
                        DataQualityRuleExecution.version_id,
                    ),
                    order_by=(
                        DataQualityRuleExecution.created_at.desc(),
                        DataQualityRuleExecution.id.desc(),
                    ),
                ).label("attempt_rank"),
            )
            .select_from(DataQualityRuleExecution)
            .join(
                DataQualityRule,
                and_(
                    DataQualityRule.id ==
                    DataQualityRuleExecution.rule_id,
                    DataQualityRule.active_version_id ==
                    DataQualityRuleExecution.version_id,
                ),
            )
            .where(
                DataQualityRuleExecution.project_id == project_id,
                DataQualityRule.status == "active",
            )
            .subquery()
        )

        rule_statement = (
            select(
                DataQualityRule.id.label("rule_id"),
                DataQualityRule.data_field_id,
                DataQualityRule.rule_name,
                DataQualityRuleVersion.id.label("version_id"),
                DataQualityRuleVersion.rule_type,
                DataQualityRuleVersion.quality_dimension,
                DataQualityRuleVersion.min_value,
                DataQualityRuleVersion.max_value,
                DataQualityRuleVersion.null_allowed,
                ranked.c.execution_id,
                ranked.c.execution_status,
                ranked.c.total_count,
                ranked.c.passing_count,
                ranked.c.violation_count,
                ranked.c.created_at,
                ranked.c.completed_at,
            )
            .select_from(DataQualityRule)
            .join(
                DataQualityRuleVersion,
                and_(
                    DataQualityRuleVersion.rule_id ==
                    DataQualityRule.id,
                    DataQualityRuleVersion.id ==
                    DataQualityRule.active_version_id,
                ),
            )
            .join(
                DataField,
                DataField.id == DataQualityRule.data_field_id,
            )
            .join(
                SourceObject,
                SourceObject.id == DataField.source_object_id,
            )
            .join(
                DataSource,
                DataSource.id == SourceObject.data_source_id,
            )
            .outerjoin(
                ranked,
                and_(
                    ranked.c.rule_id == DataQualityRule.id,
                    ranked.c.version_id == DataQualityRuleVersion.id,
                    ranked.c.attempt_rank == 1,
                ),
            )
            .where(
                DataSource.project_id == project_id,
                DataSource.is_active.is_(True),
                DataQualityRule.status == "active",
                DataQualityRuleVersion.status == "approved",
            )
        )

        evidence = [
            RuleEvidence(
                field_id=row.data_field_id,
                rule_name=row.rule_name,
                expected_min=row.min_value,
                expected_max=row.max_value,
                null_allowed=row.null_allowed,
                execution_created_at=row.created_at,
                execution_completed_at=row.completed_at,
                measurement=RuleMeasurement(
                    rule_id=row.rule_id,
                    version_id=row.version_id,
                    rule_type=row.rule_type,
                    quality_dimension=row.quality_dimension,
                    execution_id=row.execution_id,
                    status=row.execution_status,
                    total_count=row.total_count,
                    passing_count=row.passing_count,
                    violation_count=row.violation_count,
                ),
            )
            for row in db.execute(rule_statement)
        ]

    return build_project_scores(project_id, fields, evidence)
