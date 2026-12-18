"""Transactional schema snapshot history.

The caller must verify source identity, scope and complete
visibility before invoking this service.

This module does not connect to source systems and never
commits the caller's transaction.
"""

from dataclasses import asdict, replace
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.scan import Scan
from app.models.schema_snapshot import SchemaSnapshotRecord
from app.services.schema_change_detection import (
    FieldSnapshot,
    ObjectIdentity,
    ObjectSnapshot,
    SchemaSnapshot,
    compare_schema_snapshots,
)


FORMAT_VERSION = "1.0"


def build_schema_snapshot(
    data_source_id: UUID,
    scope_id: str,
    discovered_objects,
    *,
    completeness_verified: bool,
) -> SchemaSnapshot:
    """Adapt connector discovery results to the pure engine."""

    if completeness_verified is not True:
        raise ValueError(
            "Complete discovery visibility is not verified."
        )

    objects = []

    for discovered in discovered_objects:
        fields = tuple(
            FieldSnapshot(
                field_name=field.field_name,
                ordinal_position=field.ordinal_position,
                native_data_type=field.native_data_type,
                normalized_data_type=field.normalized_data_type,
                max_length=field.max_length,
                numeric_precision=field.numeric_precision,
                numeric_scale=field.numeric_scale,
                is_nullable=field.is_nullable,
                is_primary_key=field.is_primary_key,
                is_unique=field.is_unique,
                default_value=None,
            )
            for field in discovered.fields
        )

        objects.append(
            ObjectSnapshot(
                identity=ObjectIdentity(
                    discovered.catalog_name,
                    discovered.schema_name,
                    discovered.object_name,
                ),
                object_type=discovered.object_type,
                fields=fields,
            )
        )

    return SchemaSnapshot(
        data_source_id=data_source_id,
        scope_id=scope_id,
        objects=tuple(objects),
        complete=True,
        scan_status="completed",
    )


def sanitize_snapshot(
    snapshot: SchemaSnapshot,
) -> SchemaSnapshot:
    """Exclude potentially sensitive default expressions."""

    return replace(
        snapshot,
        objects=tuple(
            replace(
                obj,
                fields=tuple(
                    replace(field, default_value=None)
                    for field in obj.fields
                ),
            )
            for obj in snapshot.objects
        ),
    )


def encode_snapshot(snapshot: SchemaSnapshot) -> dict:
    """Return deterministic JSON-compatible metadata."""

    snapshot = sanitize_snapshot(snapshot)

    objects = sorted(
        snapshot.objects,
        key=lambda obj: obj.identity.sort_key(),
    )

    return {
        "objects": [
            {
                "identity": asdict(obj.identity),
                "object_type": obj.object_type,
                "fields": [
                    asdict(field)
                    for field in sorted(
                        obj.fields,
                        key=lambda field: field.field_name,
                    )
                ],
            }
            for obj in objects
        ]
    }


def decode_snapshot(
    data_source_id: UUID,
    scope_id: str,
    payload: dict,
) -> SchemaSnapshot:
    """Reconstruct a validated historical snapshot."""

    return SchemaSnapshot(
        data_source_id=data_source_id,
        scope_id=scope_id,
        objects=tuple(
            ObjectSnapshot(
                identity=ObjectIdentity(**obj["identity"]),
                object_type=obj["object_type"],
                fields=tuple(
                    FieldSnapshot(**field)
                    for field in obj["fields"]
                ),
            )
            for obj in payload["objects"]
        ),
        complete=True,
        scan_status="completed",
    )


def encode_changes(changes) -> list[dict]:
    results = []

    for change in changes:
        payload = asdict(change)
        payload["data_source_id"] = str(change.data_source_id)
        results.append(payload)

    return results


def persist_schema_snapshot(
    db: Session,
    scan_id: UUID,
    snapshot: SchemaSnapshot,
    *,
    completeness_verified: bool,
) -> SchemaSnapshotRecord:
    """Stage history in the caller's metadata transaction.

    Serialize writes for the same source using a row lock.
    Reject duplicate or out-of-order scan snapshots.
    Never modify dictionary or governance records.
    """

    if completeness_verified is not True:
        raise ValueError(
            "Complete discovery visibility is not verified."
        )

    if len(snapshot.scope_id) > 255:
        raise ValueError("Discovery scope identifier is too long.")

    snapshot = sanitize_snapshot(snapshot)

    # Validate completeness even when no baseline exists.
    compare_schema_snapshots(snapshot, snapshot)

    with db.no_autoflush:
        source = db.scalar(
            select(DataSource)
            .where(DataSource.id == snapshot.data_source_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if source is None or not source.is_active:
            raise ValueError("Active data source not found.")

        scan = db.get(Scan, scan_id)

        if (
            scan is None
            or scan.data_source_id != source.id
            or scan.scan_type != "metadata"
            or scan.status != "completed"
            or scan.started_at is None
            or scan.completed_at is None
        ):
            raise ValueError("Completed metadata scan required.")

        if db.get(SchemaSnapshotRecord, scan_id) is not None:
            raise ValueError("Scan snapshot already exists.")

        previous = db.scalar(
            select(SchemaSnapshotRecord)
            .join(
                Scan,
                Scan.id == SchemaSnapshotRecord.scan_id,
            )
            .where(
                SchemaSnapshotRecord.data_source_id == source.id,
                SchemaSnapshotRecord.scope_id == snapshot.scope_id,
            )
            .order_by(
                Scan.started_at.desc(),
                Scan.id.desc(),
            )
            .limit(1)
        )

        changes = ()

        if previous is not None:
            previous_scan = db.get(Scan, previous.scan_id)

            if (
                previous_scan is None
                or previous_scan.status != "completed"
                or previous_scan.started_at is None
                or previous_scan.completed_at is None
            ):
                raise ValueError("Invalid historical scan.")

            if scan.started_at <= previous_scan.started_at:
                raise ValueError(
                    "Out-of-order scan snapshot."
                )

            if previous.format_version != FORMAT_VERSION:
                raise ValueError(
                    "Unsupported historical snapshot format."
                )

            baseline = decode_snapshot(
                previous.data_source_id,
                previous.scope_id,
                previous.snapshot_payload,
            )

            changes = compare_schema_snapshots(
                baseline,
                snapshot,
            )

        record = SchemaSnapshotRecord(
            scan_id=scan.id,
            data_source_id=source.id,
            previous_scan_id=(
                previous.scan_id
                if previous is not None
                else None
            ),
            scope_id=snapshot.scope_id,
            format_version=FORMAT_VERSION,
            snapshot_payload=encode_snapshot(snapshot),
            change_payload=encode_changes(changes),
        )

        db.add(record)

    db.flush()

    return record
