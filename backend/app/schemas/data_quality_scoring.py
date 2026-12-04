"""Read-only Data Quality score response contracts."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel


class ScoreSummary(BaseModel):
    score: Decimal | None
    coverage: Decimal | None
    weighted_coverage: Decimal | None
    applicable_rule_count: int
    measured_rule_count: int
    unmeasured_rule_count: int


class ScoreGroup(ScoreSummary):
    group_id: str | None
    label: str
    field_count: int
    measured_field_count: int


class RuleScoreDetail(BaseModel):
    rule_id: UUID
    version_id: UUID
    data_field_id: UUID
    rule_name: str
    rule_type: str
    quality_dimension: str
    expected_min: Decimal
    expected_max: Decimal
    null_allowed: bool
    execution_id: UUID | None
    execution_status: str | None
    execution_created_at: datetime | None
    execution_completed_at: datetime | None
    total_count: int | None
    passing_count: int | None
    violation_count: int | None
    score: Decimal | None
    reason: str
    weight: Decimal


class ProjectQualityScores(BaseModel):
    project_id: UUID
    policy_version: str
    calculated_at: datetime
    execution_selection_policy: str
    weighting_policy: str
    project: ScoreGroup
    dimensions: dict[str, ScoreSummary]
    fields: list[ScoreGroup]
    source_objects: list[ScoreGroup]
    data_sources: list[ScoreGroup]
    departments: list[ScoreGroup]
    cde: ScoreGroup
    rules: list[RuleScoreDetail]
