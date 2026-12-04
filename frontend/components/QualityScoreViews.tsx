import Link from "next/link";

import {
  formatCount,
  formatPercentage,
  percentageValue,
} from "../lib/quality-scores";

import type {
  RuleScoreDetail,
  ScoreGroup,
  ScoreSummary,
} from "../lib/quality-scores";

export function ScoreMetric({
  label,
  value,
  detail,
}: {
  label: string;
  value: unknown;
  detail?: string;
}) {
  const number = percentageValue(value);

  return (
    <article className="field-quality-metric">
      <h3>{label}</h3>
      <strong>{formatPercentage(value)}</strong>

      {number !== null && (
        <progress
          max={100}
          value={number}
          aria-label={label}
          style={{
            width: "100%",
            accentColor: "var(--p)",
            marginTop: 12,
          }}
        />
      )}

      {detail && <p className="field-subtext">{detail}</p>}
    </article>
  );
}

export function ScoreOverview({
  summary,
}: {
  summary: ScoreSummary;
}) {
  return (
    <div className="field-quality-grid">
      <ScoreMetric
        label="Overall Data Quality"
        value={summary.score}
        detail="Measured rules only"
      />
      <ScoreMetric
        label="Measurement Coverage"
        value={summary.coverage}
        detail={`${summary.measured_rule_count} of ${summary.applicable_rule_count} rules measured`}
      />
      <ScoreMetric
        label="Weighted Coverage"
        value={summary.weighted_coverage}
        detail="Coverage adjusted for rule weights"
      />
      <article className="field-quality-metric">
        <h3>Unmeasured Rules</h3>
        <strong>{formatCount(summary.unmeasured_rule_count)}</strong>
        <p className="field-subtext">
          Excluded from the quality score
        </p>
      </article>
    </div>
  );
}

export function ScoreGroupTable({
  title,
  groups,
  projectId,
}: {
  title: string;
  groups: ScoreGroup[];
  projectId?: string;
}) {
  return (
    <section className="card">
      <h2>{title}</h2>

      {groups.length === 0 ? (
        <p>No groups available.</p>
      ) : (
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">Quality score</th>
                <th scope="col">Coverage</th>
                <th scope="col">Measured rules</th>
                <th scope="col">Measured fields</th>
              </tr>
            </thead>
            <tbody>
              {groups.map((group, index) => (
                <tr key={`${group.group_id ?? "unassigned"}-${index}`}>
                  <td>
                    {projectId && group.group_id ? (
                      <Link
                        href={`/dictionary/field/${encodeURIComponent(projectId)}/${encodeURIComponent(group.group_id)}`}
                        style={{ color: "var(--p)", textDecoration: "underline" }}
                      >
                        {group.label}
                      </Link>
                    ) : group.label}
                  </td>
                  <td>{formatPercentage(group.score)}</td>
                  <td>{formatPercentage(group.coverage, "Not applicable")}</td>
                  <td>
                    {group.measured_rule_count} / {group.applicable_rule_count}
                  </td>
                  <td>
                    {group.measured_field_count} / {group.field_count}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export function RuleScoreTable({
  rules,
}: {
  rules: RuleScoreDetail[];
}) {
  return (
    <section className="card">
      <h2>Expected Standards and Measured Results</h2>
      <p className="notice">
        Expected limits come from the current rule version.
        Observed results show recorded execution counts,
        not inferred minimum or maximum source values.
      </p>

      {rules.length === 0 ? (
        <p>No applicable rules are available.</p>
      ) : (
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th scope="col">Rule</th>
                <th scope="col">Expected standard</th>
                <th scope="col">Evaluated</th>
                <th scope="col">Passing</th>
                <th scope="col">Violations</th>
                <th scope="col">Score</th>
                <th scope="col">Measurement status</th>
              </tr>
            </thead>
            <tbody>
              {rules.map((rule) => (
                <tr key={rule.rule_id}>
                  <td>
                    <strong>{rule.rule_name}</strong>
                    <div className="field-subtext">
                      {rule.quality_dimension}
                    </div>
                  </td>
                  <td>
                    {String(rule.expected_min)} to {String(rule.expected_max)}
                    <div className="field-subtext">
                      {rule.null_allowed ? "Null allowed" : "Null not allowed"}
                    </div>
                  </td>
                  <td>{formatCount(rule.total_count)}</td>
                  <td>{formatCount(rule.passing_count)}</td>
                  <td>{formatCount(rule.violation_count)}</td>
                  <td>{formatPercentage(rule.score)}</td>
                  <td>
                    {rule.execution_status ?? "Not executed"}
                    <div className="field-subtext">
                      {rule.reason.replace(/_/g, " ")}
                    </div>
                    {rule.execution_completed_at && (
                      <div className="field-subtext">
                        {new Date(rule.execution_completed_at).toLocaleString()}
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
