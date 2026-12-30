export type Severity = "high" | "medium" | "informational";

export type Scan = {
  scan_id: string;
  data_source_id: string;
  previous_scan_id: string | null;
  started_at: string;
  completed_at: string;
  created_at: string;
  format_version: string;
};

export type ScanPage = {
  data_source_id: string;
  offset: number;
  limit: number;
  total: number;
  items: Scan[];
};

export type HistoricalField = {
  field_name: string;
  ordinal_position: number;
  native_data_type: string | null;
  normalized_data_type: string | null;
  max_length: number | null;
  numeric_precision: number | null;
  numeric_scale: number | null;
  is_nullable: boolean | null;
  is_primary_key: boolean;
  is_unique: boolean;
};

export type HistoricalObject = {
  catalog_name: string | null;
  schema_name: string | null;
  object_name: string;
  object_type: string;
  fields: HistoricalField[];
};

export type Snapshot = {
  scan: Scan;
  object_count: number;
  field_count: number;
  objects: HistoricalObject[];
};

export type Change = {
  data_source_id: string;
  object_identity: {
    catalog_name: string | null;
    schema_name: string | null;
    object_name: string;
  };
  field_name: string | null;
  change_type:
    | "object_added"
    | "object_removed"
    | "object_modified"
    | "field_added"
    | "field_removed"
    | "field_modified";
  severity: Severity;
  attribute: string | null;
  previous_value: string | number | boolean | null;
  current_value: string | number | boolean | null;
  values_redacted: boolean;
};

export type Comparison = {
  data_source_id: string;
  previous_scan_id: string;
  current_scan_id: string;
  total: number;
  offset: number;
  limit: number;
  severity: Record<Severity, number>;
  changes: Change[];
};

export const PAGE_SIZE = 10;

export const severityLabels: Record<Severity, string> = {
  high: "High",
  medium: "Medium",
  informational: "Informational",
};

export const severityOrder: Severity[] = [
  "high",
  "medium",
  "informational",
];

export function isId(value: unknown): value is string {
  return typeof value === "string" &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value);
}

export function pageOffset(value: unknown): number {
  if (typeof value !== "string" || !/^\d{1,7}$/.test(value)) {
    return 0;
  }

  const number = Number(value);

  return number <= 1_000_000 && number % PAGE_SIZE === 0
    ? number
    : 0;
}

export function percentage(value: number, total: number): number {
  return total > 0
    ? Math.min(100, Math.max(0, (value / total) * 100))
    : 0;
}

export function displayValue(
  value: string | number | boolean | null,
  redacted = false,
): string {
  if (redacted) return "Protected";
  if (value === null) return "—";
  if (value === true) return "Yes";
  if (value === false) return "No";
  if (value === "") return "(empty)";
  return String(value);
}

export function readable(value: string): string {
  const text = value.replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function objectPath(identity: {
  catalog_name: string | null;
  schema_name: string | null;
  object_name: string;
}): string {
  return [
    identity.catalog_name,
    identity.schema_name,
    identity.object_name,
  ].filter(Boolean).join(".");
}

export function scanDate(value: string): string {
  const date = new Date(value);

  if (Number.isNaN(date.getTime())) return "Date unavailable";

  return new Intl.DateTimeFormat("en-US", {
    dateStyle: "medium",
    timeStyle: "medium",
    timeZone: "UTC",
  }).format(date) + " UTC";
}

export function historyPath(
  source: string,
  offset = 0,
): string {
  if (!isId(source)) throw new Error("Invalid source.");

  return `/api/v1/schema-history/${source}?offset=${pageOffset(String(offset))}&limit=${PAGE_SIZE}`;
}

export function snapshotPath(
  source: string,
  scan: string,
): string {
  if (!isId(source) || !isId(scan)) {
    throw new Error("Invalid snapshot.");
  }

  return `/api/v1/schema-history/${source}/${scan}`;
}

export function comparisonPath(
  source: string,
  previous: string,
  current: string,
  offset = 0,
): string {
  if (
    !isId(source) ||
    !isId(previous) ||
    !isId(current) ||
    previous.toLowerCase() === current.toLowerCase()
  ) {
    throw new Error("Invalid scan selection.");
  }

  const params = new URLSearchParams({
    previous_scan_id: previous,
    current_scan_id: current,
    offset: String(pageOffset(String(offset))),
    limit: String(PAGE_SIZE),
  });

  return `/api/v1/schema-history/${source}/compare?${params}`;
}

export function validSummary(value: Comparison): boolean {
  if (!value || !value.severity || !Array.isArray(value.changes)) {
    return false;
  }

  if (!Number.isSafeInteger(value.total) || value.total < 0) {
    return false;
  }

  const counts = severityOrder.map(key => value.severity[key]);

  return counts.every(n => Number.isSafeInteger(n) && n >= 0) &&
    counts.reduce((a, b) => a + b, 0) === value.total &&
    value.changes.length <= PAGE_SIZE &&
    value.changes.every(change =>
      change.data_source_id === value.data_source_id &&
      severityOrder.includes(change.severity) &&
      typeof change.values_redacted === "boolean"
    );
}

export function historyLink(
  values: Record<string, string | number | undefined>,
): string {
  const params = new URLSearchParams();

  for (const [key, value] of Object.entries(values)) {
    if (value !== undefined && value !== "") {
      params.set(key, String(value));
    }
  }

  const query = params.toString();

  return `/schema-history${query ? `?${query}` : ""}`;
}
