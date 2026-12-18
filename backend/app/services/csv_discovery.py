import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app.connectors.csv_connector import CSVConnector
from app.models.data_source import DataSource
from app.models.scan import Scan
from app.services.schema_discovery_integration import stage_discovery_history
from app.services.csv_profiling import profile_csv
from app.services.discovery_persistence import (
    persist_discovered_object,
)


def discover_csv(
    db: Session,
    data_source_id: uuid.UUID,
    file_path: Path,
    *,
    verified_scope_id: str | None = None,
) -> Scan:
    """
    Discover technical metadata from a CSV file and run basic profiling.

    The source CSV is read-only.

    Persisted information includes:
    - Scan execution metadata
    - Source Object metadata
    - Data Field metadata
    - Aggregate Profiling Results

    Raw CSV rows are not persisted.

    Human-maintained governance metadata is not modified.
    """

    # ---------------------------------------------------------
    # 1. Validate the GeoVaris data source
    # ---------------------------------------------------------

    data_source = db.get(
        DataSource,
        data_source_id,
    )

    if data_source is None:
        raise ValueError(
            "Data source not found."
        )

    if data_source.source_type != "csv":
        raise ValueError(
            "CSV discovery requires a CSV data source."
        )

    connector = CSVConnector()

    # ---------------------------------------------------------
    # 2. Create the scan record
    # ---------------------------------------------------------

    scan = Scan(
        data_source_id=data_source.id,
        scan_type="metadata",
        status="running",
        started_at=datetime.now(timezone.utc),
        connector_version=connector.connector_version,
    )

    db.add(scan)
    db.commit()
    db.refresh(scan)

    try:
        # -----------------------------------------------------
        # 3. Discover normalized metadata from the CSV
        # -----------------------------------------------------

        discovered = connector.discover(
            file_path
        )

        # -----------------------------------------------------
        # 4. Persist normalized discovery metadata
        # -----------------------------------------------------

        source_object = persist_discovered_object(
            db=db,
            data_source=data_source,
            discovered=discovered,
        )

        # -----------------------------------------------------
        # 5. Run basic CSV profiling
        # -----------------------------------------------------

        profile_csv(
            db=db,
            scan_id=scan.id,
            source_object_id=source_object.id,
            file_path=file_path,
            commit=False,
        )

        # -----------------------------------------------------
        # 6. Mark the scan completed
        # -----------------------------------------------------

        scan = db.get(
            Scan,
            scan.id,
        )

        if scan is None:
            raise RuntimeError(
                "Scan record could not be reloaded."
            )

        scan.status = "completed"
        scan.completed_at = datetime.now(
            timezone.utc
        )
        scan.error_message = None

        stage_discovery_history(
            db,
            scan,
            (discovered,),
            verified_scope_id=verified_scope_id,
        )

        db.commit()
        db.refresh(scan)

        return scan

    except Exception as exc:
        # Roll back any uncommitted discovery, field, or
        # profiling changes.
        db.rollback()

        # The scan itself was committed before discovery began,
        # so reload it and record the failed execution.
        failed_scan = db.get(
            Scan,
            scan.id,
        )

        if failed_scan is not None:
            failed_scan.status = "failed"

            failed_scan.completed_at = datetime.now(
                timezone.utc
            )

            # Keep diagnostics bounded. Raw source rows are
            # never intentionally stored in this message.
            failed_scan.error_message = str(exc)[:2000]

            db.commit()
            db.refresh(failed_scan)

        raise
        