import assert from "node:assert/strict";
import { test } from "node:test";

import {
  dimensions,
  percentageValue,
  formatPercentage,
  formatCount,
  findFieldScore,
  rulesForField,
  isProjectQualityScores,
} from "../lib/quality-scores";

import type {
  ProjectQualityScores,
  RuleScoreDetail,
  ScoreGroup,
} from "../lib/quality-scores";

const summary = {
  score: "94.25",
  coverage: "50.00",
  weighted_coverage: "50.00",
  applicable_rule_count: 2,
  measured_rule_count: 1,
  unmeasured_rule_count: 1,
};

const group: ScoreGroup = {
  ...summary,
  group_id: "field-a",
  label: "Synthetic field",
  field_count: 1,
  measured_field_count: 1,
};

const rule: RuleScoreDetail = {
  rule_id: "rule-a",
  version_id: "version-a",
  data_field_id: "field-a",
  rule_name: "Synthetic range",
  rule_type: "range",
  quality_dimension: "validity",
  expected_min: "-90",
  expected_max: "90",
  null_allowed: false,
  execution_id: "execution-a",
  execution_status: "succeeded",
  execution_created_at: "2026-12-04T00:00:00Z",
  execution_completed_at: "2026-12-04T00:01:00Z",
  total_count: 100,
  passing_count: 90,
  violation_count: 10,
  score: "90",
  reason: "measured",
  weight: "1",
};

function fixture(): ProjectQualityScores {
  return {
    project_id: "project-a",
    policy_version: "1.0",
    calculated_at: "2026-12-04T00:02:00Z",
    execution_selection_policy: "current_version",
    weighting_policy: "equal",
    project: { ...group },
    dimensions: Object.fromEntries(
      dimensions.map((dimension) => [dimension, { ...summary }]),
    ),
    fields: [{ ...group }],
    source_objects: [],
    data_sources: [],
    departments: [],
    cde: { ...group },
    rules: [{ ...rule }],
  };
}

test("decimal string is formatted", () => {
  assert.equal(formatPercentage("94.25"), "94.25%");
});

test("numeric percentage is formatted", () => {
  assert.equal(formatPercentage(100), "100.00%");
});

test("zero is a measured score", () => {
  assert.equal(formatPercentage("0"), "0.00%");
});

test("null is not measured", () => {
  assert.equal(formatPercentage(null), "Not measured");
});

test("coverage fallback can differ", () => {
  assert.equal(formatPercentage(null, "Not applicable"), "Not applicable");
});

test("empty strings are not zero", () => {
  assert.equal(percentageValue(""), null);
  assert.equal(percentageValue("  "), null);
});

test("invalid numeric values rejected", () => {
  for (const value of [-1, 101, Infinity, NaN, "invalid", true, {}]) {
    assert.equal(percentageValue(value), null);
  }
});

test("count zero differs from missing count", () => {
  assert.equal(formatCount(0), "0");
  assert.equal(formatCount(null), "Unavailable");
});

test("unsafe integer count is not displayed as exact", () => {
  assert.equal(
    formatCount(Number.MAX_SAFE_INTEGER + 1),
    "Unavailable",
  );
});

test("six quality dimensions supported", () => {
  assert.equal(dimensions.length, 6);
  assert.ok(dimensions.includes("accuracy"));
});

test("field score selection is scoped", () => {
  assert.equal(findFieldScore(fixture(), "field-a")?.score, "94.25");
  assert.equal(findFieldScore(fixture(), "field-b"), undefined);
});

test("field rule selection is scoped", () => {
  assert.equal(rulesForField(fixture(), "field-a").length, 1);
  assert.equal(rulesForField(fixture(), "field-b").length, 0);
});

test("missing score response is safe", () => {
  assert.equal(findFieldScore(null, "field-a"), undefined);
  assert.deepEqual(rulesForField(null, "field-a"), []);
});

test("valid scoring response accepted", () => {
  assert.equal(isProjectQualityScores(fixture(), "project-a"), true);
});

test("wrong project response rejected", () => {
  assert.equal(isProjectQualityScores(fixture(), "project-b"), false);
});

test("malformed response rejected", () => {
  for (const value of [null, [], {}, "invalid"]) {
    assert.equal(isProjectQualityScores(value, "project-a"), false);
  }
});

test("invalid score rejected", () => {
  const data = fixture();
  data.project.score = "101";
  assert.equal(isProjectQualityScores(data, "project-a"), false);
});

test("inconsistent rule totals rejected", () => {
  const data = fixture();
  data.project.measured_rule_count = 3;
  assert.equal(isProjectQualityScores(data, "project-a"), false);
});

test("missing dimension rejected", () => {
  const data = fixture();
  delete data.dimensions.accuracy;
  assert.equal(isProjectQualityScores(data, "project-a"), false);
});

test("unmeasured score accepted", () => {
  const data = fixture();
  data.project.score = null;
  assert.equal(isProjectQualityScores(data, "project-a"), true);
});

test("malformed rule evidence rejected", () => {
  const data = fixture();
  data.rules[0].violation_count = -1;
  assert.equal(isProjectQualityScores(data, "project-a"), false);
});

test("missing execution evidence remains unmeasured", () => {
  const data = fixture();
  data.rules[0] = {
    ...rule,
    execution_id: null,
    execution_status: null,
    execution_created_at: null,
    execution_completed_at: null,
    total_count: null,
    passing_count: null,
    violation_count: null,
    score: null,
    reason: "not_executed",
  };

  assert.equal(isProjectQualityScores(data, "project-a"), true);
});
