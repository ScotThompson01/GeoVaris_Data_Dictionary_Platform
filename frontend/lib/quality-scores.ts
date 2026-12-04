export type Percentage = string | number | null;

export type ScoreSummary = {
  score: Percentage;
  coverage: Percentage;
  weighted_coverage: Percentage;
  applicable_rule_count: number;
  measured_rule_count: number;
  unmeasured_rule_count: number;
};

export type ScoreGroup = ScoreSummary & {
  group_id: string | null;
  label: string;
  field_count: number;
  measured_field_count: number;
};

export type RuleScoreDetail = {
  rule_id: string;
  version_id: string;
  data_field_id: string;
  rule_name: string;
  rule_type: string;
  quality_dimension: string;
  expected_min: string | number;
  expected_max: string | number;
  null_allowed: boolean;
  execution_id: string | null;
  execution_status: string | null;
  execution_created_at: string | null;
  execution_completed_at: string | null;
  total_count: number | null;
  passing_count: number | null;
  violation_count: number | null;
  score: Percentage;
  reason: string;
  weight: string | number;
};

export type ProjectQualityScores = {
  project_id: string;
  policy_version: string;
  calculated_at: string;
  execution_selection_policy: string;
  weighting_policy: string;
  project: ScoreGroup;
  dimensions: Record<string, ScoreSummary>;
  fields: ScoreGroup[];
  source_objects: ScoreGroup[];
  data_sources: ScoreGroup[];
  departments: ScoreGroup[];
  cde: ScoreGroup;
  rules: RuleScoreDetail[];
};

export const dimensions = [
  "completeness",
  "validity",
  "uniqueness",
  "consistency",
  "accuracy",
  "timeliness",
] as const;

export function percentageValue(value: unknown): number | null {
  if (
    typeof value !== "number" &&
    typeof value !== "string"
  ) {
    return null;
  }

  if (typeof value === "string" && !value.trim()) {
    return null;
  }

  const number = Number(value);

  return Number.isFinite(number) &&
    number >= 0 &&
    number <= 100
    ? number
    : null;
}

export function formatPercentage(
  value: unknown,
  fallback = "Not measured",
): string {
  const number = percentageValue(value);

  return number === null
    ? fallback
    : `${number.toFixed(2)}%`;
}

export function formatCount(value: number | null): string {
  return typeof value === "number" &&
    Number.isSafeInteger(value) &&
    value >= 0
    ? value.toLocaleString()
    : "Unavailable";
}

export function findFieldScore(
  data: ProjectQualityScores | null,
  fieldId: string,
): ScoreGroup | undefined {
  return data?.fields.find(
    (field) => field.group_id === fieldId,
  );
}

export function rulesForField(
  data: ProjectQualityScores | null,
  fieldId: string,
): RuleScoreDetail[] {
  return data?.rules.filter(
    (rule) => rule.data_field_id === fieldId,
  ) ?? [];
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" &&
    value !== null &&
    !Array.isArray(value);
}

function count(value: unknown): boolean {
  return typeof value === "number" &&
    Number.isSafeInteger(value) &&
    value >= 0;
}

function percentage(value: unknown): boolean {
  return value === null || percentageValue(value) !== null;
}

function summary(value: unknown): boolean {
  if (!record(value)) return false;

  return percentage(value.score) &&
    percentage(value.coverage) &&
    percentage(value.weighted_coverage) &&
    count(value.applicable_rule_count) &&
    count(value.measured_rule_count) &&
    count(value.unmeasured_rule_count) &&
    Number(value.applicable_rule_count) ===
      Number(value.measured_rule_count) +
      Number(value.unmeasured_rule_count);
}

function group(value: unknown): boolean {
  return record(value) &&
    summary(value) &&
    typeof value.label === "string" &&
    (value.group_id === null ||
      typeof value.group_id === "string") &&
    count(value.field_count) &&
    count(value.measured_field_count) &&
    Number(value.measured_field_count) <= Number(value.field_count);
}

function decimal(value: unknown): boolean {
  return (
    typeof value === "number" ||
    (typeof value === "string" && value.trim() !== "")
  ) && Number.isFinite(Number(value));
}

function rule(value: unknown): boolean {
  if (!record(value)) return false;

  const textFields = [
    "rule_id",
    "version_id",
    "data_field_id",
    "rule_name",
    "rule_type",
    "quality_dimension",
    "reason",
  ];

  return textFields.every(
    (key) => typeof value[key] === "string",
  ) &&
    decimal(value.expected_min) &&
    decimal(value.expected_max) &&
    decimal(value.weight) &&
    typeof value.null_allowed === "boolean" &&
    percentage(value.score) &&
    ["total_count", "passing_count", "violation_count"].every(
      (key) => value[key] === null || count(value[key]),
    ) &&
    [
      "execution_id",
      "execution_status",
      "execution_created_at",
      "execution_completed_at",
    ].every(
      (key) => value[key] === null ||
        typeof value[key] === "string",
    );
}

export function isProjectQualityScores(
  value: unknown,
  projectId: string,
): value is ProjectQualityScores {
  if (!record(value)) return false;

  return value.project_id === projectId &&
    typeof value.policy_version === "string" &&
    typeof value.calculated_at === "string" &&
    Number.isFinite(Date.parse(value.calculated_at)) &&
    typeof value.execution_selection_policy === "string" &&
    typeof value.weighting_policy === "string" &&
    group(value.project) &&
    group(value.cde) &&
    record(value.dimensions) &&
    dimensions.every(
      (dimension) =>
        summary((value.dimensions as Record<string, unknown>)[dimension]),
    ) &&
    ["fields", "source_objects", "data_sources", "departments"].every(
      (key) => Array.isArray(value[key]) &&
        (value[key] as unknown[]).every(group),
    ) &&
    Array.isArray(value.rules) &&
    value.rules.every(rule);
}

export async function getProjectQualityScores(
  projectId: string,
  signal?: AbortSignal,
): Promise<ProjectQualityScores> {
  const response = await fetch(
    `/api/data/projects/${encodeURIComponent(projectId)}/quality-scores`,
    {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      signal,
    },
  );

  if (response.status === 401) {
    throw new Error("Your session has expired. Please sign in again.");
  }

  if (response.status === 403 || response.status === 404) {
    throw new Error("Quality scores are unavailable for this project.");
  }

  if (response.status === 409) {
    throw new Error("Quality measurement evidence requires review.");
  }

  if (!response.ok) {
    throw new Error("Unable to load quality scores.");
  }

  const data: unknown = await response.json();

  if (!isProjectQualityScores(data, projectId)) {
    throw new Error("Invalid quality score response.");
  }

  return data;
}
