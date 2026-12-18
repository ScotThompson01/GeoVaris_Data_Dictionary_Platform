"""Internal integration of discovery and schema history.

A verified scope identifier must originate from trusted
server-side source identity and completeness verification.

It must never be accepted directly from an untrusted API
request or inferred from successful connector execution.
"""

from sqlalchemy.orm import Session

from app.models.scan import Scan
from app.services.schema_snapshot_persistence import (
    build_schema_snapshot,
    persist_schema_snapshot,
)


def stage_discovery_history(
    db: Session,
    scan: Scan,
    discovered_objects,
    *,
    verified_scope_id: str | None = None,
) -> None:
    """Stage history without committing the discovery transaction."""

    if verified_scope_id is None:
        return

    if (
        not isinstance(verified_scope_id, str)
        or not verified_scope_id.strip()
        or len(verified_scope_id) > 255
    ):
        raise ValueError("Invalid verified discovery scope.")

    snapshot = build_schema_snapshot(
        scan.data_source_id,
        verified_scope_id,
        discovered_objects,
        completeness_verified=True,
    )

    persist_schema_snapshot(
        db,
        scan.id,
        snapshot,
        completeness_verified=True,
    )
