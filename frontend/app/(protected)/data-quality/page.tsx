"use client";

import { useEffect, useState } from "react";

import { getProjects } from "../../../lib/api";
import type { Project } from "../../../lib/types";

import {
  dimensions,
  getProjectQualityScores,
} from "../../../lib/quality-scores";

import type {
  ProjectQualityScores,
} from "../../../lib/quality-scores";

import {
  ScoreMetric,
  ScoreOverview,
  ScoreGroupTable,
  RuleScoreTable,
} from "../../../components/QualityScoreViews";

export default function DataQualityPage() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState("");
  const [scores, setScores] = useState<ProjectQualityScores | null>(null);
  const [loadingProjects, setLoadingProjects] = useState(true);
  const [loadingScores, setLoadingScores] = useState(false);
  const [projectError, setProjectError] = useState("");
  const [scoreError, setScoreError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    let active = true;

    getProjects()
      .then((items) => {
        if (!active) return;

        setProjects(items);
        setProjectId(items[0]?.id ?? "");
      })
      .catch(() => {
        if (active) {
          setProjectError("Unable to load available projects.");
        }
      })
      .finally(() => {
        if (active) setLoadingProjects(false);
      });

    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    setScores(null);
    setScoreError("");

    if (!projectId) {
      setLoadingScores(false);
      return;
    }

    const controller = new AbortController();

    setLoadingScores(true);

    getProjectQualityScores(projectId, controller.signal)
      .then((result) => {
        if (!controller.signal.aborted) setScores(result);
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) {
          setScoreError(
            error instanceof Error
              ? error.message
              : "Unable to load quality scores.",
          );
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingScores(false);
      });

    return () => controller.abort();
  }, [projectId, refresh]);

  const current =
    scores?.project_id === projectId ? scores : null;

  return (
    <div className="field-governance-workspace">
      <section className="card">
        <p className="eyebrow">DATA QUALITY</p>
        <h1>Data Quality Dashboard</h1>
        <p>
          Understand measured data quality, rule coverage and violations.
        </p>

        <div className="form">
          <label>
            Project
            <select
              value={projectId}
              disabled={loadingProjects}
              onChange={(event) => {
                setScores(null);
                setScoreError("");
                setProjectId(event.target.value);
              }}
            >
              <option value="">Select a project</option>
              {projects.map((project) => (
                <option key={project.id} value={project.id}>
                  {project.name}
                </option>
              ))}
            </select>
          </label>

          <button
            type="button"
            disabled={!projectId || loadingScores}
            onClick={() => {
              setScores(null);
              setRefresh((value) => value + 1);
            }}
          >
            Refresh recorded scores
          </button>
        </div>

        <p className="notice">
          Refreshing scores reads existing measurement results.
          It does not execute rules or connect to source systems.
        </p>
      </section>

      {loadingProjects && <p role="status">Loading projects...</p>}
      {projectError && <p role="alert">{projectError}</p>}

      {!loadingProjects && !projectError && projects.length === 0 && (
        <section className="card">
          No accessible projects are available.
        </section>
      )}

      {loadingScores && <p role="status">Loading recorded scores...</p>}
      {scoreError && <p role="alert">{scoreError}</p>}

      {!loadingScores && current && (
        <>
          <section className="card">
            <h2>Project Quality Overview</h2>
            <ScoreOverview summary={current.project} />

            <div className="field-quality-grid">
              <ScoreMetric
                label="Critical Data Element Quality"
                value={current.cde.score}
              />
              <ScoreMetric
                label="Critical Data Element Coverage"
                value={current.cde.coverage}
              />
              <article className="field-quality-metric">
                <h3>Measured Fields</h3>
                <strong>
                  {current.project.measured_field_count}
                  {" / "}
                  {current.project.field_count}
                </strong>
              </article>
            </div>

            <p className="notice">
              A high score with low coverage does not demonstrate
              that the entire project meets its data standards.
            </p>

            {current.project.applicable_rule_count === 0 && (
              <p>No applicable rules have been defined.</p>
            )}

            <details>
              <summary>Scoring methodology</summary>
              <p>Policy version: {current.policy_version}</p>
              <p>Weighting: {current.weighting_policy}</p>
              <p>
                Execution selection: {current.execution_selection_policy}
              </p>
              <p>
                Calculated: {new Date(current.calculated_at).toLocaleString()}
              </p>
            </details>
          </section>

          <section className="card">
            <h2>Data Quality Dimensions</h2>
            <div className="field-quality-grid">
              {dimensions.map((dimension) => (
                <ScoreMetric
                  key={dimension}
                  label={dimension.charAt(0).toUpperCase() + dimension.slice(1)}
                  value={current.dimensions[dimension]?.score}
                  detail={`${current.dimensions[dimension]?.measured_rule_count ?? 0} measured rules`}
                />
              ))}
            </div>
            <p className="notice">
              Accuracy requires evidence from a trusted reference source.
              Unmeasured dimensions are not assigned an artificial score.
            </p>
          </section>

          <ScoreGroupTable
            title="Department Scorecard"
            groups={current.departments}
          />

          <ScoreGroupTable
            title="Data Source Scorecard"
            groups={current.data_sources}
          />

          <ScoreGroupTable
            title="Table and Object Scorecard"
            groups={current.source_objects}
          />

          <ScoreGroupTable
            title="Field Scorecard"
            groups={current.fields}
            projectId={projectId}
          />

          <RuleScoreTable rules={current.rules} />
        </>
      )}
    </div>
  );
}
