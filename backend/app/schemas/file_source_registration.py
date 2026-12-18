"""Request and response contracts for trusted file registration."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class FileSourceRegistrationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    registered_file_name: str = Field(
        min_length=1,
        max_length=255,
        strict=True,
    )

    is_active: bool = Field(
        default=True,
        strict=True,
    )

    expected_revision: int = Field(
        ge=0,
        strict=True,
    )


class FileSourceRegistrationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    data_source_id: uuid.UUID
    registered_file_name: str
    registration_revision: int
    is_active: bool
    created_at: datetime
    updated_at: datetime
