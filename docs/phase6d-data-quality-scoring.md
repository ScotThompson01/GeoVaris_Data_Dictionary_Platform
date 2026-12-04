# GeoVaris Phase 6D - Data Quality Scoring

Clean data. Confident results.

## Development acceptance

Date: 2026-12-04
Checkpoint: 1564D.1-R2
Scoring policy: 1.0

## Scoring

Rule score = passing_count / total_count * 100.

Successful execution, positive population and consistent
counts are required.

Zero is a measured score. Missing measurements, unsuccessful
executions and empty populations are unmeasured.

Aggregates use measured rules only. Exact ratios are retained
before final percentage rounding.

The engine supports configurable weights. The current API
uses equal rule weights.

## Measurement coverage

Coverage is measured applicable rules divided by all applicable
rules. Weighted coverage applies configured rule weights.

Scores must be displayed alongside measurement coverage.

Example: one measured rule scoring 80 percent and one
unmeasured rule produce 80 percent quality and 50 percent
measurement coverage.

## Evidence selection

Only active rules and approved active versions are included.

The latest created execution attempt for the active version
determines measurement eligibility. Unsuccessful attempts
remain unmeasured rather than falling back to older results.

## Aggregation

Supported scopes:

- Project
- Field
- Source object
- Data source
- Department
- Critical Data Elements
- Quality dimension

Current measurement support is range-based validity.

Completeness, uniqueness, consistency, accuracy and timeliness
remain unmeasured until supported evidence is available.

Accuracy requires trusted reference evidence.

## API and security

GET /api/v1/projects/{project_id}/quality-scores

Authentication and project authorization are required.
Responses use Cache-Control: no-store.

Scoring reads persisted aggregate metadata. It does not
execute rules, connect to source systems or modify source data.

Database-enforced read-only transaction compatibility was
validated. The production database role is not thereby
established as read-only.

## Frontend

The project dashboard and dictionary field details display
scores, coverage and rule measurement evidence.

The authenticated proxy scopes requests to the selected project.

Measured zero and unmeasured values are distinct.

Expected range boundaries and passing/violation counts are
displayed. Observed minimum and maximum values are not yet
available from this scoring endpoint.

Unsafe JavaScript integer counts are not displayed as exact.

## Validation

- Offline backend regression: 3112 passed.
- Historical integration tests: 60 skipped.
- PostgreSQL scoring and HTTP tests: 11 passed.
- Frontend scoring tests: 22 passed.
- Combined accepted passing tests: 3145.
- TypeScript validation: passed.
- Next.js production build: passed.
- Disposable database revision: 0032.
- Production deployment changes: none.
- Source execution activation: none.

Permanent PostgreSQL scoring tests require explicit
GEOVARIS_SCORING_DISPOSABLE_TEST=1 opt-in.

The fixture checks database host, database name, username
and migration revision. These checks do not prove isolation.

Run live tests only in an isolated disposable environment.

The live tests passed before the opt-in guard was added.
Default skip behavior was validated separately.

## Outstanding work

- Isolated browser acceptance.
- Historical live regression.
- Production deployment acceptance.
- Disconnected frontend build validation.
- Additional measurement types.
- Observed range statistics.
- Historical score snapshots and trends.
- Business-domain and enterprise aggregation.
- Configurable weights through the UI.
- Large-project performance and snapshot consistency.

Development acceptance is not production release readiness.
Existing production execution restrictions remain in effect.
