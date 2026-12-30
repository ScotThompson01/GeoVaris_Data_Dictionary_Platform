import assert from "node:assert/strict";
import { test } from "node:test";

import {
  isId,
  pageOffset,
  percentage,
  displayValue,
  readable,
  objectPath,
  scanDate,
  historyPath,
  snapshotPath,
  comparisonPath,
  historyLink,
  validSummary,
  severityOrder,
} from "../lib/schema-history";

import type { Comparison } from "../lib/schema-history";

const source = "11111111-1111-4111-8111-111111111111";
const earlier = "22222222-2222-4222-8222-222222222222";
const later = "33333333-3333-4333-8333-333333333333";

function comparison(): Comparison {
  return {
    data_source_id: source,
    previous_scan_id: earlier,
    current_scan_id: later,
    total: 6,
    offset: 0,
    limit: 10,
    severity: { high: 3, medium: 2, informational: 1 },
    changes: [],
  };
}

test("WP15 accepts UUID identifiers", () => {
  assert.equal(isId(source), true);
});

test("WP15 rejects URL injection", () => {
  assert.equal(isId("../projects"), false);
});

test("WP15 rejects missing identifiers", () => {
  assert.equal(isId(undefined), false);
});

test("WP15 accepts timeline page offsets", () => {
  assert.equal(pageOffset("20"), 20);
});

test("WP15 rejects negative page offsets", () => {
  assert.equal(pageOffset("-10"), 0);
});

test("WP15 rejects excessive offsets", () => {
  assert.equal(pageOffset("1000010"), 0);
});

test("WP15 rejects unaligned offsets", () => {
  assert.equal(pageOffset("13"), 0);
});

test("WP15 constructs history service path", () => {
  assert.equal(
    historyPath(source, 20),
    `/api/v1/schema-history/${source}?offset=20&limit=10`,
  );
});

test("WP15 rejects invalid history source", () => {
  assert.throws(() => historyPath("invalid"));
});

test("WP15 constructs scoped snapshot path", () => {
  assert.equal(
    snapshotPath(source, earlier),
    `/api/v1/schema-history/${source}/${earlier}`,
  );
});

test("WP15 rejects invalid snapshot identifier", () => {
  assert.throws(() => snapshotPath(source, "../secret"));
});

test("WP15 handles missing dates", () => {
  assert.equal(scanDate("invalid"), "Date unavailable");
});

test("WP15 presents historical timestamps in UTC", () => {
  assert.match(scanDate("2026-12-30T12:00:00Z"), /UTC$/);
});

test("WP15 preserves selected source during navigation", () => {
  assert.ok(historyLink({ source, offset: 10 }).includes(source));
});

test("WP16 binds both comparison scans", () => {
  const path = comparisonPath(source, earlier, later);
  assert.ok(path.includes(`previous_scan_id=${earlier}`));
  assert.ok(path.includes(`current_scan_id=${later}`));
});

test("WP16 rejects identical scans", () => {
  assert.throws(() => comparisonPath(source, earlier, earlier));
});

test("WP16 rejects invalid comparison paths", () => {
  assert.throws(() => comparisonPath(source, earlier, "../admin"));
});

test("WP16 supports comparison pagination", () => {
  assert.ok(comparisonPath(source, earlier, later, 30).includes("offset=30"));
});

test("WP16 hides redacted values", () => {
  assert.equal(displayValue("confidential", true), "Protected");
});

test("WP16 retains negative numeric scale", () => {
  assert.equal(displayValue(-2), "-2");
});

test("WP16 preserves zero values", () => {
  assert.equal(displayValue(0), "0");
});

test("WP16 distinguishes false from missing values", () => {
  assert.equal(displayValue(false), "No");
  assert.notEqual(displayValue(false), displayValue(null));
});

test("WP16 preserves empty string meaning", () => {
  assert.equal(displayValue(""), "(empty)");
});

test("WP16 constructs qualified object names", () => {
  assert.equal(objectPath({
    catalog_name: "Sales",
    schema_name: "dbo",
    object_name: "Customers",
  }), "Sales.dbo.Customers");
});

test("WP16 supports absent catalog names", () => {
  assert.equal(objectPath({
    catalog_name: null,
    schema_name: "public",
    object_name: "accounts",
  }), "public.accounts");
});

test("WP16 renders change classifications", () => {
  assert.equal(readable("field_modified"), "Field modified");
});

test("WP17 recognizes all severity categories", () => {
  assert.deepEqual(severityOrder, ["high", "medium", "informational"]);
});

test("WP17 calculates severity distribution", () => {
  assert.equal(percentage(3, 6), 50);
});

test("WP17 handles zero changes", () => {
  assert.equal(percentage(0, 0), 0);
});

test("WP17 prevents excessive chart width", () => {
  assert.equal(percentage(12, 10), 100);
});

test("WP17 accepts reconciled severity counts", () => {
  assert.equal(validSummary(comparison()), true);
});

test("WP17 rejects inconsistent severity totals", () => {
  const value = comparison();
  value.total = 99;
  assert.equal(validSummary(value), false);
});

test("WP17 rejects negative severity counts", () => {
  const value = comparison();
  value.severity.high = -1;
  assert.equal(validSummary(value), false);
});

test("WP17 rejects fractional severity counts", () => {
  const value = comparison();
  value.severity.high = 1.5;
  assert.equal(validSummary(value), false);
});

test("WP17 accepts unchanged schema totals", () => {
  const value = comparison();
  value.total = 0;
  value.severity = { high: 0, medium: 0, informational: 0 };
  assert.equal(validSummary(value), true);
});

test("WP17 rejects cross-source comparison changes", () => {
  const value = comparison();

  value.changes.push({
    data_source_id: later,
    object_identity: {
      catalog_name: null,
      schema_name: "public",
      object_name: "accounts",
    },
    field_name: "amount",
    change_type: "field_modified",
    severity: "high",
    attribute: "numeric_scale",
    previous_value: 2,
    current_value: 4,
    values_redacted: false,
  });

  assert.equal(validSummary(value), false);
});
