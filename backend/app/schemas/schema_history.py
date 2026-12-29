"""Read-only historical schema API response contracts."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class HistoryModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HistoricalField(HistoryModel):
    field_name: str
    ordinal_position: int
    native_data_type: str | None
    normalized_data_type: str | None
    max_length: int | None
    numeric_precision: int | None
    numeric_scale: int | None
    is_nullable: bool | None
    is_primary_key: bool
    is_unique: bool


class HistoricalObject(HistoryModel):
    catalog_name: str | None
    schema_name: str | None
    object_name: str
    object_type: str
    fields: list[HistoricalField]


class HistoricalScan(HistoryModel):
    scan_id: UUID
    data_source_id: UUID
    previous_scan_id: UUID | None
    started_at: datetime
    completed_at: datetime
    created_at: datetime
    format_version: str


class HistoricalScanPage(HistoryModel):
    data_source_id: UUID
    offset: int
    limit: int
    total: int
    items: list[HistoricalScan]


class HistoricalSnapshot(HistoryModel):
    scan: HistoricalScan
    object_count: int
    field_count: int
    objects: list[HistoricalObject]


class HistoricalIdentity(HistoryModel):
    catalog_name: str | None
    schema_name: str | None
    object_name: str


class HistoricalChange(HistoryModel):
    data_source_id: UUID
    object_identity: HistoricalIdentity
    field_name: str | None
    change_type: Literal[
        "object_added",
        "object_removed",
        "object_modified",
        "field_added",
        "field_removed",
        "field_modified",
    ]
    severity: Literal["high", "medium", "informational"]
    attribute: str | None
    previous_value: str | int | bool | None
    current_value: str | int | bool | None
    values_redacted: bool


class HistoricalSeveritySummary(HistoryModel):
    high: int
    medium: int
    informational: int


class HistoricalComparison(HistoryModel):
    data_source_id: UUID
    previous_scan_id: UUID
    current_scan_id: UUID
    total: int
    offset: int
    limit: int
    severity: HistoricalSeveritySummary
    changes: list[HistoricalChange]
