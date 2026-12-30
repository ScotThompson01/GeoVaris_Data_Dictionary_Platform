import { cookies } from "next/headers";
import { notFound, redirect } from "next/navigation";

import { backendFetch } from "../../../lib/backend";
import { requireSession } from "../../../lib/require-session";

import type { Project, DataSource } from "../../../lib/types";
import type {
  ScanPage,
  Snapshot,
  Comparison,
} from "../../../lib/schema-history";

import {
  PAGE_SIZE,
  comparisonPath,
  displayValue,
  historyLink,
  historyPath,
  isId,
  objectPath,
  pageOffset,
  percentage,
  readable,
  scanDate,
  severityLabels,
  severityOrder,
  snapshotPath,
  validSummary,
} from "../../../lib/schema-history";

import styles from "./history.module.css";

export const dynamic = "force-dynamic";
export const revalidate = 0;

type Query = Record<string, string | string[] | undefined>;

type Result<T> = {
  value: T | null;
  error: string;
};

function parameter(query: Query, key: string): string {
  const value = query[key];
  return typeof value === "string" ? value : "";
}

async function read<T>(
  path: string,
  token: string,
): Promise<Result<T>> {
  let response: Response;

  try {
    response = await backendFetch(path, {
      method: "GET",
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
    });
  } catch {
    return {
      value: null,
      error: "The data service is unavailable. Please try again.",
    };
  }

  if (response.status === 401) redirect("/sign-in");

  if (!response.ok) {
    const messages: Record<number, string> = {
      403: "You do not have access to this resource.",
      404: "History is unavailable or access has been withdrawn.",
      409: "These snapshots have incompatible discovery scopes or formats.",
      422: "Select two different scans in chronological order.",
    };

    return {
      value: null,
      error: messages[response.status] ??
        "Historical information could not be retrieved.",
    };
  }

  try {
    return {
      value: await response.json() as T,
      error: "",
    };
  } catch {
    return {
      value: null,
      error: "The data service returned an invalid response.",
    };
  }
}

function Notice({ children }: { children: string }) {
  return <div className={styles.notice} role="alert">{children}</div>;
}

function Pager({
  total, offset, url,
}: {
  total: number;
  offset: number;
  url: (offset: number) => string;
}) {
  if (total <= PAGE_SIZE && offset === 0) return null;

  return (
    <nav className={styles.pager} aria-label="Results pagination">
      {offset > 0 && (
        <a href={url(Math.max(0, offset - PAGE_SIZE))}>Previous</a>
      )}

      <span>
        {offset < total
          ? `${offset + 1}–${Math.min(total, offset + PAGE_SIZE)} of ${total}`
          : "No results on this page"}
      </span>

      {offset + PAGE_SIZE < total &&
        offset + PAGE_SIZE <= 1_000_000 && (
        <a href={url(offset + PAGE_SIZE)}>Next</a>
      )}
    </nav>
  );
}

function Dashboard({ result }: { result: Comparison }) {
  return (
    <section className={styles.panel} aria-labelledby="summary-title">
      <div className={styles.eyebrow}>Change dashboard</div>
      <h2 id="summary-title">Schema change summary</h2>

      <div className={styles.metrics}>
        <article className={styles.total}>
          <span>Total changes</span>
          <strong>{result.total.toLocaleString("en-US")}</strong>
          <small>Selected scan pair</small>
        </article>

        {severityOrder.map(level => (
          <article key={level} className={styles[level]}>
            <span>{severityLabels[level]}</span>
            <strong>{result.severity[level]}</strong>
            <small>
              {percentage(result.severity[level], result.total).toFixed(1)}% of changes
            </small>
          </article>
        ))}
      </div>

      {result.total > 0 ? (
        <>
          <h3>Severity distribution</h3>

          <div className={styles.bar} aria-hidden="true">
            {severityOrder.map(level => (
              <span
                key={level}
                className={styles[level]}
                style={{
                  width: `${percentage(result.severity[level], result.total)}%`,
                }}
              />
            ))}
          </div>

          <div className={styles.legend}>
            {severityOrder.map(level => (
              <span key={level}>
                <i className={styles[level]} />
                {severityLabels[level]} · {result.severity[level]}
              </span>
            ))}
          </div>
        </>
      ) : (
        <p className={styles.success}>
          No schema changes were detected between these scans.
        </p>
      )}

      <p className={styles.muted}>
        Counts include all comparison pages. Severity reflects schema
        changes and does not represent a data quality score.
      </p>
    </section>
  );
}

function SnapshotDetails({ result }: { result: Snapshot }) {
  return (
    <section className={styles.panel} id="snapshot">
      <div className={styles.eyebrow}>Snapshot details</div>
      <h2>{scanDate(result.scan.started_at)}</h2>

      <p className={styles.muted}>
        {result.object_count} objects · {result.field_count} fields
      </p>

      {result.objects.length === 0 && (
        <p>No objects were recorded for this snapshot.</p>
      )}

      {result.objects.map((object, index) => (
        <details key={index} className={styles.object}>
          <summary>
            {objectPath(object)} · {object.object_type} · {object.fields.length} fields
          </summary>

          <div className={styles.tableWrap}>
            <table>
              <thead>
                <tr>
                  <th>Position</th>
                  <th>Field</th>
                  <th>Native type</th>
                  <th>Length</th>
                  <th>Precision</th>
                  <th>Scale</th>
                  <th>Nullable</th>
                  <th>Primary key</th>
                  <th>Unique</th>
                </tr>
              </thead>
              <tbody>
                {object.fields.map(field => (
                  <tr key={field.ordinal_position}>
                    <td>{field.ordinal_position}</td>
                    <td>{field.field_name}</td>
                    <td>{displayValue(field.native_data_type)}</td>
                    <td>{displayValue(field.max_length)}</td>
                    <td>{displayValue(field.numeric_precision)}</td>
                    <td>{displayValue(field.numeric_scale)}</td>
                    <td>{displayValue(field.is_nullable)}</td>
                    <td>{displayValue(field.is_primary_key)}</td>
                    <td>{displayValue(field.is_unique)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      ))}
    </section>
  );
}

export default async function SchemaHistoryPage({
  searchParams,
}: {
  searchParams: Promise<Query>;
}) {
  if (process.env.GEOVARIS_SCHEMA_HISTORY_UI_ENABLED !== "true") {
    notFound();
  }

  await requireSession();

  const token = (await cookies()).get("geovaris_session")?.value;

  if (!token) redirect("/sign-in");

  const query = await searchParams;

  const requestedProject = parameter(query, "project");
  const requestedSource = parameter(query, "source");
  const requestedScan = parameter(query, "scan");
  const previous = parameter(query, "previous");
  const current = parameter(query, "current");

  const offset = pageOffset(parameter(query, "offset"));
  const changeOffset = pageOffset(parameter(query, "changes"));

  const projectResponse = await read<Project[]>("/api/v1/projects", token);

  if (!Array.isArray(projectResponse.value)) {
    return <Notice>{projectResponse.error || "Projects unavailable."}</Notice>;
  }

  const projects = projectResponse.value;

  const project = requestedProject
    ? projects.find(p => p.id === requestedProject)
    : projects[0];

  if (requestedProject && !project) {
    return <Notice>Project unavailable or access denied.</Notice>;
  }

  let sources: DataSource[] = [];
  let sourceError = "";

  if (project && isId(project.id)) {
    const result = await read<DataSource[]>(
      `/api/v1/data-sources?project_id=${project.id}`,
      token,
    );

    if (Array.isArray(result.value)) {
      sources = result.value.filter(s =>
        s.project_id === project.id && isId(s.id)
      );
    } else {
      sourceError = result.error || "Data sources unavailable.";
    }
  }

  const source = requestedSource
    ? sources.find(item => item.id === requestedSource)
    : sources[0];

  if (requestedSource && !source && !sourceError) {
    sourceError = "Data source unavailable for this project.";
  }

  const base = {
    project: project?.id,
    source: source?.id,
  };

  let history: ScanPage | null = null;
  let snapshot: Snapshot | null = null;
  let comparison: Comparison | null = null;
  let historyError = "";
  let detailError = "";
  let comparisonError = "";

  if (source) {
    const result = await read<ScanPage>(
      historyPath(source.id, offset),
      token,
    );

    if (
      result.value &&
      result.value.data_source_id === source.id &&
      result.value.offset === offset &&
      Array.isArray(result.value.items) &&
      result.value.items.every(item =>
        item.data_source_id === source.id && isId(item.scan_id)
      )
    ) {
      history = result.value;
    } else {
      historyError = result.error || "Historical scan information is invalid.";
    }

    if (history && requestedScan) {
      if (!isId(requestedScan)) {
        detailError = "Invalid snapshot selection.";
      } else {
        const detail = await read<Snapshot>(
          snapshotPath(source.id, requestedScan),
          token,
        );

        if (
          detail.value?.scan?.scan_id === requestedScan &&
          detail.value.scan.data_source_id === source.id &&
          Array.isArray(detail.value.objects)
        ) {
          snapshot = detail.value;
        } else {
          detailError = detail.error || "Snapshot details unavailable.";
        }
      }
    }

    if (history && previous && current) {
      if (
        !isId(previous) ||
        !isId(current) ||
        previous.toLowerCase() === current.toLowerCase()
      ) {
        comparisonError = "Select two different historical scans.";
      } else {
        const result = await read<Comparison>(
          comparisonPath(source.id, previous, current, changeOffset),
          token,
        );

        if (
          result.value &&
          result.value.data_source_id === source.id &&
          result.value.previous_scan_id === previous &&
          result.value.current_scan_id === current &&
          result.value.offset === changeOffset &&
          validSummary(result.value)
        ) {
          comparison = result.value;
        } else {
          comparisonError = result.error || "Comparison unavailable.";
        }
      }
    }
  }

  const selection = {
    ...base,
    offset,
    previous: isId(previous) ? previous : undefined,
    current: isId(current) ? current : undefined,
  };

  function selectedLabel(id: string): string {
    if (!isId(id)) return "Select a scan";
    const match = history?.items.find(item => item.scan_id === id);
    return match
      ? scanDate(match.started_at)
      : `Scan ${id.slice(0, 8)}…`;
  }

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div>
          <div className={styles.eyebrow}>Data dictionary</div>
          <h1>Schema history</h1>
          <p>Explore historical structures and compare discovery scans.</p>
        </div>

        <a href={historyLink(base)} className={styles.secondary}>
          Reset view
        </a>
      </header>

      <section className={styles.panel}>
        <div className={styles.filters}>
          <form method="get" action="/schema-history">
            <label htmlFor="history-project">Project</label>
            <select
              name="project"
              id="history-project"
              defaultValue={project?.id}
              disabled={!projects.length}
            >
              {projects.map(item => (
                <option key={item.id} value={item.id}>{item.name}</option>
              ))}
            </select>
            <button disabled={!projects.length}>Open project</button>
          </form>

          {project && (
            <form method="get" action="/schema-history">
              <input type="hidden" name="project" value={project.id} />
              <label htmlFor="history-source">Data source</label>
              <select
                id="history-source"
                name="source"
                defaultValue={source?.id}
                disabled={!sources.length}
              >
                {sources.map(item => (
                  <option key={item.id} value={item.id}>
                    {item.name} · {item.source_type}
                  </option>
                ))}
              </select>
              <button disabled={!sources.length}>Open history</button>
            </form>
          )}
        </div>

        {!projects.length && <p>No accessible projects.</p>}

        {project && !sources.length && !sourceError && (
          <p>This project has no accessible data sources.</p>
        )}

        {sourceError && <Notice>{sourceError}</Notice>}
      </section>

      {historyError && <Notice>{historyError}</Notice>}

      {history && source && (
        <>
          <section className={styles.panel}>
            <div className={styles.eyebrow}>Historical timeline</div>
            <h2>{source.name}</h2>
            <p className={styles.muted}>
              {history.total} recorded snapshots · Newest first
            </p>

            {history.total === 0 && (
              <div className={styles.empty}>
                <h3>No historical snapshots yet</h3>
                <p>Verified historical scans will appear here when available.</p>
              </div>
            )}

            <div className={styles.timeline}>
              {history.items.map(scan => (
                <article key={scan.scan_id} className={styles.scan}>
                  <div>
                    <strong>{scanDate(scan.started_at)}</strong>
                    <small>Scan {scan.scan_id}</small>
                    <small>Completed {scanDate(scan.completed_at)}</small>
                  </div>

                  <div className={styles.actions}>
                    <a href={historyLink({
                      ...selection,
                      scan: scan.scan_id,
                    }) + "#snapshot"}>
                      View details
                    </a>

                    <a href={historyLink({
                      ...selection,
                      previous: scan.scan_id,
                      current: current === scan.scan_id ? undefined : selection.current,
                    }) + "#compare"}>
                      {previous === scan.scan_id ? "Earlier selected" : "Set earlier"}
                    </a>

                    <a href={historyLink({
                      ...selection,
                      current: scan.scan_id,
                      previous: previous === scan.scan_id ? undefined : selection.previous,
                    }) + "#compare"}>
                      {current === scan.scan_id ? "Later selected" : "Set later"}
                    </a>

                    {isId(scan.previous_scan_id) && (
                      <a className={styles.primary}
                        href={historyLink({
                          ...base,
                          offset,
                          previous: scan.previous_scan_id,
                          current: scan.scan_id,
                        }) + "#compare"}>
                        Compare with previous
                      </a>
                    )}
                  </div>
                </article>
              ))}
            </div>

            <Pager
              total={history.total}
              offset={offset}
              url={next => historyLink({ ...selection, offset: next })}
            />
          </section>

          {detailError && <Notice>{detailError}</Notice>}
          {snapshot && <SnapshotDetails result={snapshot} />}

          {history.total > 1 && (
            <section className={styles.panel} id="compare">
              <div className={styles.eyebrow}>Schema comparison</div>
              <h2>Compare historical scans</h2>

              <div className={styles.pair}>
                <div>
                  <span>Earlier scan</span>
                  <strong>{selectedLabel(previous)}</strong>
                </div>
                <div>
                  <span>Later scan</span>
                  <strong>{selectedLabel(current)}</strong>
                </div>
              </div>

              <p className={styles.muted}>
                Select an earlier and a later scan from the timeline.
                Selections are retained when navigating timeline pages.
              </p>

              <div className={styles.actions}>
                {isId(previous) && isId(current) && (
                  <a href={historyLink({
                    ...base,
                    offset,
                    previous: current,
                    current: previous,
                  }) + "#compare"}>
                    Swap scans
                  </a>
                )}

                <a href={historyLink({ ...base, offset })}>
                  Clear comparison
                </a>
              </div>

              {comparisonError && <Notice>{comparisonError}</Notice>}
            </section>
          )}

          {comparison && (
            <>
              <Dashboard result={comparison} />

              <section className={styles.panel} id="changes">
                <div className={styles.eyebrow}>Comparison details</div>
                <h2>What changed?</h2>

                {comparison.total > 0 && (
                  <div className={styles.tableWrap}>
                    <table>
                      <thead>
                        <tr>
                          <th>Severity</th>
                          <th>Object / field</th>
                          <th>Change</th>
                          <th>Attribute</th>
                          <th>Previous value</th>
                          <th>Current value</th>
                        </tr>
                      </thead>
                      <tbody>
                        {comparison.changes.map((change, index) => (
                          <tr key={changeOffset + index}>
                            <td>
                              <span className={
                                `${styles.badge} ${styles[change.severity]}`
                              }>
                                {severityLabels[change.severity]}
                              </span>
                            </td>

                            <td>
                              <strong>{objectPath(change.object_identity)}</strong>
                              {change.field_name && (
                                <small>{change.field_name}</small>
                              )}
                            </td>

                            <td>{readable(change.change_type)}</td>
                            <td>{change.attribute
                              ? readable(change.attribute) : "—"}</td>
                            <td className={styles.before}>
                              {displayValue(
                                change.previous_value,
                                change.values_redacted,
                              )}
                            </td>
                            <td className={styles.after}>
                              {displayValue(
                                change.current_value,
                                change.values_redacted,
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}

                <Pager
                  total={comparison.total}
                  offset={changeOffset}
                  url={next => historyLink({
                    ...selection,
                    changes: next,
                  }) + "#changes"}
                />
              </section>
            </>
          )}
        </>
      )}
    </div>
  );
}
