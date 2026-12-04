"""Deterministic Data Quality scoring from aggregate measurements.

No database access, source connections, execution admission or
persistence is performed by this module.

Policy v1:
- Scores use successful, nonempty aggregate measurements only.
- Missing or unsuccessful measurements reduce coverage.
- Rule weights are positive, finite Decimal values.
- Aggregation uses exact fractions before presentation rounding.
- Duplicate rule identities are rejected.
- Current execution evidence supports range/validity rules only.

Callers must establish authorization, measurement provenance,
applicability and current rule-version selection before scoring.
"""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Iterable
from uuid import UUID


SCORING_POLICY_VERSION = "1.0"

QUALITY_DIMENSIONS = (
    "completeness",
    "validity",
    "uniqueness",
    "consistency",
    "accuracy",
    "timeliness",
)

EXECUTION_STATUSES = frozenset({
    "pending",
    "running",
    "succeeded",
    "failed",
    "incomplete",
    "status_uncertain",
    "cancelled",
})

MAX_COUNT = 2**63 - 1


def _require_uuid(value: UUID) -> None:
    if not isinstance(value, UUID):
        raise ValueError("Scoring identity must be a UUID.")


def _require_weight(value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("Weight must be a finite Decimal.")

    if not Decimal("0.000001") <= value <= Decimal("1000000"):
        raise ValueError("Weight is outside the supported range.")

    if value.as_tuple().exponent < -6:
        raise ValueError("Weight supports at most six decimal places.")


def _require_count(value: int) -> None:
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise ValueError("Count must be a nonnegative BigInteger.")


def _percent(ratio: Fraction | None) -> Decimal | None:
    """Round a ratio to percentage with two decimal places, half up."""
    if ratio is None:
        return None

    scaled = ratio * 10000
    whole, remainder = divmod(scaled.numerator, scaled.denominator)

    if remainder * 2 >= scaled.denominator:
        whole += 1

    return Decimal(f"{whole // 100}.{whole % 100:02d}")


@dataclass(frozen=True, slots=True)
class RuleMeasurement:
    """One applicable rule and its selected execution evidence.

    This is a calculation input, not an authorization decision.
    A missing execution is represented by status=None and no counts.
    """

    rule_id: UUID
    version_id: UUID
    quality_dimension: str = "validity"
    rule_type: str = "range"
    execution_id: UUID | None = None
    status: str | None = None
    total_count: int | None = None
    passing_count: int | None = None
    violation_count: int | None = None
    weight: Decimal = Decimal("1")

    def __post_init__(self) -> None:
        _require_uuid(self.rule_id)
        _require_uuid(self.version_id)
        _require_weight(self.weight)

        if self.quality_dimension not in QUALITY_DIMENSIONS:
            raise ValueError("Unknown quality dimension.")

        # The current persisted execution model supports only this
        # combination. Future evidence adapters must be explicit.
        if (
            self.rule_type != "range"
            or self.quality_dimension != "validity"
        ):
            raise ValueError("Unsupported measurement evidence type.")

        if self.status is not None:
            if self.status not in EXECUTION_STATUSES:
                raise ValueError("Unknown execution status.")
            _require_uuid(self.execution_id)
        elif self.execution_id is not None:
            raise ValueError("Execution status is required.")

        counts = (
            self.total_count,
            self.passing_count,
            self.violation_count,
        )

        for count in counts:
            if count is not None:
                _require_count(count)

        if self.status == "succeeded":
            if any(count is None for count in counts):
                raise ValueError("Successful execution requires counts.")

            if self.total_count != (
                self.passing_count + self.violation_count
            ):
                raise ValueError("Execution counts must balance.")

        elif self.status is None and any(
            count is not None for count in counts
        ):
            raise ValueError("Counts require execution evidence.")


@dataclass(frozen=True, slots=True)
class RuleScore:
    measurement: RuleMeasurement
    ratio: Fraction | None
    reason: str
    policy_version: str = SCORING_POLICY_VERSION

    @property
    def score(self) -> Decimal | None:
        return _percent(self.ratio)


@dataclass(frozen=True, slots=True)
class AggregateScore:
    """Aggregate of unique applicable rules, not unique source rows."""

    applicable_rule_count: int
    measured_rule_count: int
    total_weight: Fraction
    measured_weight: Fraction
    weighted_ratio_sum: Fraction
    policy_version: str = SCORING_POLICY_VERSION

    @property
    def unmeasured_rule_count(self) -> int:
        return self.applicable_rule_count - self.measured_rule_count

    @property
    def ratio(self) -> Fraction | None:
        if not self.measured_weight:
            return None
        return self.weighted_ratio_sum / self.measured_weight

    @property
    def score(self) -> Decimal | None:
        return _percent(self.ratio)

    @property
    def coverage(self) -> Decimal | None:
        if not self.applicable_rule_count:
            return None

        return _percent(Fraction(
            self.measured_rule_count,
            self.applicable_rule_count,
        ))

    @property
    def weighted_coverage(self) -> Decimal | None:
        if not self.total_weight:
            return None

        return _percent(self.measured_weight / self.total_weight)


def calculate_rule_score(
    measurement: RuleMeasurement,
) -> RuleScore:
    """Calculate a score without interpreting failed work as bad data."""
    if not isinstance(measurement, RuleMeasurement):
        raise ValueError("RuleMeasurement input is required.")

    if measurement.status is None:
        return RuleScore(measurement, None, "not_executed")

    if measurement.status != "succeeded":
        return RuleScore(
            measurement,
            None,
            f"execution_{measurement.status}",
        )

    if measurement.total_count == 0:
        return RuleScore(measurement, None, "empty_dataset")

    ratio = Fraction(
        measurement.passing_count,
        measurement.total_count,
    )

    return RuleScore(measurement, ratio, "measured")


def aggregate_rule_scores(
    measurements: Iterable[RuleMeasurement],
) -> AggregateScore:
    """Aggregate original measurements without intermediate rounding.

    Each applicable rule may appear once. Historical executions and
    multiple versions of the same rule must not be mixed by callers.
    """

    seen: set[UUID] = set()
    seen_executions: set[UUID] = set()

    applicable = 0
    measured = 0

    total_weight = Fraction(0)
    measured_weight = Fraction(0)
    weighted_ratio_sum = Fraction(0)

    for measurement in measurements:
        result = calculate_rule_score(measurement)

        if measurement.rule_id in seen:
            raise ValueError("Duplicate applicable rule identity.")

        seen.add(measurement.rule_id)

        if measurement.execution_id is not None:
            if measurement.execution_id in seen_executions:
                raise ValueError("Duplicate execution identity.")

            seen_executions.add(measurement.execution_id)

        weight = Fraction(measurement.weight)

        applicable += 1
        total_weight += weight

        if result.ratio is not None:
            measured += 1
            measured_weight += weight
            weighted_ratio_sum += result.ratio * weight

    return AggregateScore(
        applicable_rule_count=applicable,
        measured_rule_count=measured,
        total_weight=total_weight,
        measured_weight=measured_weight,
        weighted_ratio_sum=weighted_ratio_sum,
    )


def calculate_dimension_scores(
    measurements: Iterable[RuleMeasurement],
) -> dict[str, AggregateScore]:
    """Return all dimensions, leaving unsupported ones unmeasured."""

    records = tuple(measurements)

    # Validate uniqueness across the entire input collection.
    aggregate_rule_scores(records)

    return {
        dimension: aggregate_rule_scores(
            record
            for record in records
            if record.quality_dimension == dimension
        )
        for dimension in QUALITY_DIMENSIONS
    }
