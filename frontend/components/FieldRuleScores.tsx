"use client";

import { useEffect, useState } from "react";

import {
  findFieldScore,
  getProjectQualityScores,
  rulesForField,
} from "../lib/quality-scores";

import type {
  ProjectQualityScores,
} from "../lib/quality-scores";

import {
  ScoreOverview,
  RuleScoreTable,
} from "./QualityScoreViews";

export default function FieldRuleScores({
  projectId,
  fieldId,
}: {
  projectId: string;
  fieldId: string;
}) {
  const [data, setData] = useState<ProjectQualityScores | null>(null);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState("");

  useEffect(() => {
    const controller = new AbortController();

    setData(null);
    setMessage("");
    setLoading(true);

    getProjectQualityScores(projectId, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setData(result);
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setMessage("Recorded rule scores are unavailable.");
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    return () => controller.abort();
  }, [projectId]);

  const current = data?.project_id === projectId ? data : null;
  const field = findFieldScore(current, fieldId);

  return (
    <>
      <section className="card">
        <h2>Field Rule Quality</h2>
        <p className="notice">
          Quality scores are based on recorded rule executions,
          independently of observed profiling statistics.
        </p>

        {loading && <p role="status">Loading rule scores...</p>}
        {message && <p role="alert">{message}</p>}

        {!loading && !message && !field && (
          <p>No field rule score is available.</p>
        )}

        {!loading && field && (
          <ScoreOverview summary={field} />
        )}
      </section>

      {!loading && current && !message && (
        <RuleScoreTable rules={rulesForField(current, fieldId)} />
      )}
    </>
  );
}
