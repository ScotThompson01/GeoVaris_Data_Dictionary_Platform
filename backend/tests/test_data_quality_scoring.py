"""Offline tests for deterministic Data Quality scoring."""

import unittest
from dataclasses import replace
from decimal import Decimal, localcontext
from fractions import Fraction
from uuid import uuid4

from app.services.data_quality_scoring import (
    MAX_COUNT,
    QUALITY_DIMENSIONS,
    SCORING_POLICY_VERSION,
    RuleMeasurement,
    aggregate_rule_scores,
    calculate_dimension_scores,
    calculate_rule_score,
)


def measurement(
    total=100,
    passing=90,
    *,
    weight=Decimal("1"),
):
    return RuleMeasurement(
        rule_id=uuid4(),
        version_id=uuid4(),
        execution_id=uuid4(),
        status="succeeded",
        total_count=total,
        passing_count=passing,
        violation_count=total - passing,
        weight=weight,
    )


def missing(weight=Decimal("1")):
    return RuleMeasurement(
        rule_id=uuid4(),
        version_id=uuid4(),
        weight=weight,
    )


class RuleScoreTests(unittest.TestCase):

    def test_standard_score(self):
        result = calculate_rule_score(measurement())
        self.assertEqual(result.score, Decimal("90.00"))
        self.assertEqual(result.reason, "measured")

    def test_all_pass(self):
        result = calculate_rule_score(measurement(100, 100))
        self.assertEqual(result.score, Decimal("100.00"))

    def test_all_fail(self):
        result = calculate_rule_score(measurement(100, 0))
        self.assertEqual(result.score, Decimal("0.00"))

    def test_empty_dataset(self):
        result = calculate_rule_score(measurement(0, 0))
        self.assertIsNone(result.score)
        self.assertEqual(result.reason, "empty_dataset")

    def test_not_executed(self):
        result = calculate_rule_score(missing())
        self.assertIsNone(result.score)
        self.assertEqual(result.reason, "not_executed")

    def test_unsuccessful_statuses(self):
        for status in (
            "pending",
            "running",
            "failed",
            "incomplete",
            "status_uncertain",
            "cancelled",
        ):
            with self.subTest(status=status):
                record = replace(measurement(), status=status)
                result = calculate_rule_score(record)
                self.assertIsNone(result.score)
                self.assertEqual(
                    result.reason,
                    f"execution_{status}",
                )

    def test_failed_without_counts(self):
        record = replace(
            missing(),
            execution_id=uuid4(),
            status="failed",
        )
        self.assertIsNone(calculate_rule_score(record).score)

    def test_half_up_rounding(self):
        result = calculate_rule_score(measurement(32, 1))
        self.assertEqual(result.score, Decimal("3.13"))

    def test_repeating_fraction(self):
        result = calculate_rule_score(measurement(3, 2))
        self.assertEqual(result.score, Decimal("66.67"))

    def test_big_integer_counts(self):
        result = calculate_rule_score(
            measurement(MAX_COUNT, MAX_COUNT - 1)
        )
        self.assertEqual(result.score, Decimal("100.00"))
        self.assertLess(result.ratio, Fraction(1))

    def test_exact_ratio_retained(self):
        result = calculate_rule_score(measurement(3, 1))
        self.assertEqual(result.ratio, Fraction(1, 3))

    def test_decimal_context_independence(self):
        with localcontext() as context:
            context.prec = 2
            result = calculate_rule_score(measurement(3, 2))
            self.assertEqual(result.score, Decimal("66.67"))

    def test_policy_version(self):
        result = calculate_rule_score(measurement())
        self.assertEqual(
            result.policy_version,
            SCORING_POLICY_VERSION,
        )


class InputValidationTests(unittest.TestCase):

    def test_negative_count_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), total_count=-1)

    def test_boolean_count_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), passing_count=True)

    def test_float_count_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), passing_count=90.0)

    def test_count_overflow_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), total_count=MAX_COUNT + 1)

    def test_unbalanced_counts_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), violation_count=11)

    def test_missing_success_counts_rejected(self):
        for name in (
            "total_count",
            "passing_count",
            "violation_count",
        ):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    replace(measurement(), **{name: None})

    def test_unknown_status_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), status="complete")

    def test_missing_execution_identity_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), execution_id=None)

    def test_identity_without_status_rejected(self):
        with self.assertRaises(ValueError):
            replace(missing(), execution_id=uuid4())

    def test_counts_without_execution_rejected(self):
        with self.assertRaises(ValueError):
            replace(missing(), total_count=100)

    def test_invalid_rule_identity_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), rule_id="not-a-uuid")

    def test_invalid_version_identity_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), version_id=None)

    def test_invalid_weights_rejected(self):
        for weight in (
            Decimal("0"),
            Decimal("-1"),
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("1000001"),
            Decimal("0.0000001"),
            Decimal("1.0000001"),
            1,
            1.5,
            True,
        ):
            with self.subTest(weight=weight):
                with self.assertRaises(ValueError):
                    replace(measurement(), weight=weight)

    def test_weight_boundaries(self):
        for weight in (
            Decimal("0.000001"),
            Decimal("1000000"),
        ):
            with self.subTest(weight=weight):
                self.assertEqual(
                    missing(weight).weight,
                    weight,
                )

    def test_unknown_dimension_rejected(self):
        with self.assertRaises(ValueError):
            replace(
                measurement(),
                quality_dimension="unknown",
            )

    def test_accuracy_not_inferred(self):
        with self.assertRaises(ValueError):
            replace(
                measurement(),
                quality_dimension="accuracy",
            )

    def test_unsupported_rule_type_rejected(self):
        with self.assertRaises(ValueError):
            replace(measurement(), rule_type="regex")

    def test_other_dimensions_not_yet_supported(self):
        for dimension in QUALITY_DIMENSIONS:
            if dimension == "validity":
                continue
            with self.subTest(dimension=dimension):
                with self.assertRaises(ValueError):
                    replace(
                        measurement(),
                        quality_dimension=dimension,
                    )


class AggregateScoreTests(unittest.TestCase):

    def test_equal_weighting(self):
        result = aggregate_rule_scores([
            measurement(100, 80),
            measurement(100, 100),
        ])
        self.assertEqual(result.score, Decimal("90.00"))
        self.assertEqual(result.coverage, Decimal("100.00"))

    def test_configurable_weighting(self):
        result = aggregate_rule_scores([
            measurement(100, 80, weight=Decimal("3")),
            measurement(100, 100, weight=Decimal("1")),
        ])
        self.assertEqual(result.score, Decimal("85.00"))

    def test_rule_weighting_not_row_weighting(self):
        result = aggregate_rule_scores([
            measurement(10, 10),
            measurement(1000, 0),
        ])
        self.assertEqual(result.score, Decimal("50.00"))

    def test_missing_rule_reduces_coverage(self):
        result = aggregate_rule_scores([
            measurement(100, 90),
            missing(),
        ])
        self.assertEqual(result.score, Decimal("90.00"))
        self.assertEqual(result.coverage, Decimal("50.00"))
        self.assertEqual(result.unmeasured_rule_count, 1)

    def test_weighted_coverage(self):
        result = aggregate_rule_scores([
            measurement(weight=Decimal("1")),
            missing(Decimal("3")),
        ])
        self.assertEqual(result.coverage, Decimal("50.00"))
        self.assertEqual(
            result.weighted_coverage,
            Decimal("25.00"),
        )

    def test_failed_rule_reduces_coverage(self):
        result = aggregate_rule_scores([
            measurement(),
            replace(measurement(), status="failed"),
        ])
        self.assertEqual(result.score, Decimal("90.00"))
        self.assertEqual(result.measured_rule_count, 1)

    def test_empty_dataset_reduces_coverage(self):
        result = aggregate_rule_scores([
            measurement(),
            measurement(0, 0),
        ])
        self.assertEqual(result.coverage, Decimal("50.00"))

    def test_all_unmeasured(self):
        result = aggregate_rule_scores([missing(), missing()])
        self.assertIsNone(result.score)
        self.assertEqual(result.coverage, Decimal("0.00"))
        self.assertEqual(
            result.weighted_coverage,
            Decimal("0.00"),
        )

    def test_no_applicable_rules(self):
        result = aggregate_rule_scores([])
        self.assertIsNone(result.score)
        self.assertIsNone(result.coverage)
        self.assertIsNone(result.weighted_coverage)

    def test_zero_score_is_measured(self):
        result = aggregate_rule_scores([
            measurement(100, 0),
        ])
        self.assertEqual(result.score, Decimal("0.00"))
        self.assertEqual(result.measured_rule_count, 1)
        self.assertEqual(result.coverage, Decimal("100.00"))

    def test_duplicate_rule_rejected(self):
        record = measurement()
        with self.assertRaises(ValueError):
            aggregate_rule_scores([record, record])

    def test_multiple_versions_rejected(self):
        record = measurement()
        other = replace(
            record,
            version_id=uuid4(),
            execution_id=uuid4(),
        )
        with self.assertRaises(ValueError):
            aggregate_rule_scores([record, other])

    def test_duplicate_execution_rejected(self):
        record = measurement()
        other = replace(record, rule_id=uuid4())
        with self.assertRaises(ValueError):
            aggregate_rule_scores([record, other])

    def test_no_intermediate_rounding(self):
        result = aggregate_rule_scores([
            measurement(3, 1),
            measurement(3, 2),
        ])
        self.assertEqual(result.ratio, Fraction(1, 2))
        self.assertEqual(result.score, Decimal("50.00"))

    def test_fractional_weights(self):
        result = aggregate_rule_scores([
            measurement(100, 80, weight=Decimal("0.25")),
            measurement(100, 100, weight=Decimal("0.75")),
        ])
        self.assertEqual(result.score, Decimal("95.00"))

    def test_order_independence(self):
        records = [
            measurement(3, 1),
            measurement(7, 5),
            missing(),
        ]
        self.assertEqual(
            aggregate_rule_scores(records),
            aggregate_rule_scores(reversed(records)),
        )

    def test_generator_input(self):
        result = aggregate_rule_scores(
            measurement() for _ in range(5)
        )
        self.assertEqual(result.applicable_rule_count, 5)
        self.assertEqual(result.score, Decimal("90.00"))

    def test_all_dimensions_returned(self):
        result = calculate_dimension_scores([measurement()])
        self.assertEqual(
            tuple(result),
            QUALITY_DIMENSIONS,
        )
        self.assertEqual(
            result["validity"].score,
            Decimal("90.00"),
        )
        for dimension in QUALITY_DIMENSIONS:
            if dimension != "validity":
                self.assertIsNone(result[dimension].score)

    def test_dimension_duplicates_rejected(self):
        record = measurement()
        with self.assertRaises(ValueError):
            calculate_dimension_scores([record, record])

    def test_aggregate_policy_version(self):
        result = aggregate_rule_scores([])
        self.assertEqual(
            result.policy_version,
            SCORING_POLICY_VERSION,
        )


if __name__ == "__main__":
    unittest.main()
