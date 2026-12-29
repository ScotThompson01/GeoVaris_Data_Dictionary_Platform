"""Authorized read-only access to verified historical metadata."""

from collections import Counter
from dataclasses import asdict
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.models.data_source import DataSource
from app.models.project_access import ProjectAccess
from app.models.scan import Scan
from app.models.schema_snapshot import SchemaSnapshotRecord
from app.schemas.schema_history import (
    HistoricalChange,
    HistoricalComparison,
    HistoricalField,
    HistoricalObject,
    HistoricalScan,
    HistoricalScanPage,
    HistoricalSeveritySummary,
    HistoricalSnapshot,
)
from app.services.schema_change_detection import (
    compare_schema_snapshots,
)
from app.services.schema_snapshot_persistence import (
    FORMAT_VERSION,
    decode_snapshot,
    encode_changes,
    sanitize_snapshot,
)


MAX_PAGE_SIZE = 100


def _missing():
    raise HTTPException(
        status_code=404,
        detail="Schema history not found.",
    )


def _invalid_history():
    raise HTTPException(
        status_code=409,
        detail="Historical metadata is unavailable for comparison.",
    )


def _page(offset, limit):
    if (
        type(offset) is not int
        or type(limit) is not int
        or offset < 0
        or offset > 1_000_000
        or not 1 <= limit <= MAX_PAGE_SIZE
    ):
        raise HTTPException(
            status_code=422,
            detail="Invalid history pagination.",
        )


def _identity(user_id, data_source_id):
    if type(user_id) is not UUID or type(data_source_id) is not UUID:
        _missing()


def _access(user_id, data_source_id):
    source = DataSource.__table__
    grant = ProjectAccess.__table__

    return (
        select(source.c.id)
        .select_from(
            source.join(
                grant,
                grant.c.project_id == source.c.project_id,
            )
        )
        .where(
            source.c.id == data_source_id,
            source.c.is_active.is_(True),
            grant.c.user_id == user_id,
        )
    )


def _require_access(db, user_id, data_source_id):
    _identity(user_id, data_source_id)

    if db.scalar(_access(user_id, data_source_id)) is None:
        _missing()


def _history_query(user_id, data_source_id, *, payload=False):
    history = SchemaSnapshotRecord.__table__
    scan = Scan.__table__

    columns = [
        history.c.scan_id,
        history.c.data_source_id,
        history.c.previous_scan_id,
        history.c.scope_id,
        history.c.format_version,
        history.c.created_at,
        scan.c.started_at,
        scan.c.completed_at,
    ]

    if payload:
        columns.append(history.c.snapshot_payload)

    return (
        select(*columns)
        .select_from(
            history.join(
                scan,
                and_(
                    scan.c.id == history.c.scan_id,
                    scan.c.data_source_id == history.c.data_source_id,
                ),
            )
        )
        .where(
            history.c.data_source_id == data_source_id,
            history.c.data_source_id.in_(
                _access(user_id, data_source_id)
            ),
            scan.c.scan_type == "metadata",
            scan.c.status == "completed",
            scan.c.started_at.is_not(None),
            scan.c.completed_at.is_not(None),
            scan.c.completed_at >= scan.c.started_at,
        )
    )


def _scan(row):
    return HistoricalScan(
        scan_id=row["scan_id"],
        data_source_id=row["data_source_id"],
        previous_scan_id=row["previous_scan_id"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        created_at=row["created_at"],
        format_version=row["format_version"],
    )


def _decode(row):
    if row["format_version"] != FORMAT_VERSION:
        _invalid_history()

    if (
        type(row["scope_id"]) is not str
        or not row["scope_id"].strip()
    ):
        _invalid_history()

    payload = row["snapshot_payload"]

    if type(payload) is not dict or type(
        payload.get("objects")
    ) is not list:
        _invalid_history()

    try:
        result = decode_snapshot(
            row["data_source_id"],
            row["scope_id"],
            payload,
        )

        return sanitize_snapshot(result)

    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
    ):
        _invalid_history()


def _read_one(db, user_id, data_source_id, scan_id):
    if type(scan_id) is not UUID:
        _missing()

    statement = _history_query(
        user_id,
        data_source_id,
        payload=True,
    ).where(
        SchemaSnapshotRecord.__table__.c.scan_id == scan_id
    )

    row = db.execute(statement).mappings().one_or_none()

    if row is None:
        _missing()

    return row


def list_schema_history(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    offset: int = 0,
    limit: int = 25,
):
    """List completed metadata scans in deterministic newest-first order."""

    _page(offset, limit)

    with db.no_autoflush:
        _require_access(db, user_id, data_source_id)

        statement = _history_query(user_id, data_source_id)

        total = db.scalar(
            select(func.count()).select_from(
                statement.subquery()
            )
        )

        rows = db.execute(
            statement.order_by(
                Scan.__table__.c.started_at.desc(),
                Scan.__table__.c.id.desc(),
            )
            .offset(offset)
            .limit(limit)
        ).mappings().all()

        return HistoricalScanPage(
            data_source_id=data_source_id,
            offset=offset,
            limit=limit,
            total=total,
            items=[_scan(row) for row in rows],
        )


def get_schema_snapshot(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    scan_id: UUID,
):
    """Return allowlisted historical technical metadata."""

    with db.no_autoflush:
        _require_access(db, user_id, data_source_id)

        row = _read_one(
            db, user_id, data_source_id, scan_id
        )

        snapshot = _decode(row)
        objects = []

        for obj in snapshot.objects:
            fields = []

            for item in obj.fields:
                fields.append(
                    HistoricalField(
                        field_name=item.field_name,
                        ordinal_position=item.ordinal_position,
                        native_data_type=item.native_data_type,
                        normalized_data_type=item.normalized_data_type,
                        max_length=item.max_length,
                        numeric_precision=item.numeric_precision,
                        numeric_scale=item.numeric_scale,
                        is_nullable=item.is_nullable,
                        is_primary_key=item.is_primary_key,
                        is_unique=item.is_unique,
                    )
                )

            objects.append(
                HistoricalObject(
                    catalog_name=obj.identity.catalog_name,
                    schema_name=obj.identity.schema_name,
                    object_name=obj.identity.object_name,
                    object_type=obj.object_type,
                    fields=fields,
                )
            )

        return HistoricalSnapshot(
            scan=_scan(row),
            object_count=len(objects),
            field_count=sum(len(obj.fields) for obj in objects),
            objects=objects,
        )


def compare_schema_history(
    db: Session,
    *,
    user_id: UUID,
    data_source_id: UUID,
    previous_scan_id: UUID,
    current_scan_id: UUID,
    offset: int = 0,
    limit: int = 25,
):
    """Compare two chronological snapshots within the same verified scope."""

    _page(offset, limit)

    with db.no_autoflush:
        _require_access(db, user_id, data_source_id)

        if previous_scan_id == current_scan_id:
            raise HTTPException(
                status_code=422,
                detail="Two distinct scans are required.",
            )

        previous = _read_one(
            db, user_id, data_source_id, previous_scan_id
        )

        current = _read_one(
            db, user_id, data_source_id, current_scan_id
        )

        if previous["scope_id"] != current["scope_id"]:
            _invalid_history()

        if (
            previous["started_at"],
            previous["scan_id"].int,
        ) >= (
            current["started_at"],
            current["scan_id"].int,
        ):
            raise HTTPException(
                status_code=422,
                detail="Scans must be in chronological order.",
            )

        old_snapshot = _decode(previous)
        new_snapshot = _decode(current)

        try:
            changes = compare_schema_snapshots(
                old_snapshot,
                new_snapshot,
            )
        except (ValueError, TypeError):
            _invalid_history()

        totals = Counter(change.severity for change in changes)

        page = encode_changes(
            changes[offset:offset + limit]
        )

        return HistoricalComparison(
            data_source_id=data_source_id,
            previous_scan_id=previous_scan_id,
            current_scan_id=current_scan_id,
            total=len(changes),
            offset=offset,
            limit=limit,
            severity=HistoricalSeveritySummary(
                high=totals["high"],
                medium=totals["medium"],
                informational=totals["informational"],
            ),
            changes=[
                HistoricalChange.model_validate(item)
                for item in page
            ],
        )
