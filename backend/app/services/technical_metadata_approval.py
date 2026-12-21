"""Compare approved technical field metadata with normalized observations.

This module performs no database access, configuration loading,
authorization, persistence, or runtime activation.

Approval parsing and orchestration remain separate responsibilities.
"""

from dataclasses import dataclass, field

from app.connectors.base import DiscoveredField


class TechnicalMetadataApprovalError(ValueError):
    """Technical metadata differs from approved evidence."""


def _require(condition):
    if not condition:
        raise TechnicalMetadataApprovalError(
            "Technical metadata approval verification failed."
        )


def _text(value):
    return (
        type(value) is str
        and 0 < len(value) <= 255
        and value == value.strip()
        and not any(ord(character) < 32 for character in value)
        and not any(127 <= ord(character) <= 159 for character in value)
    )


def _optional_nonnegative(value):
    return value is None or (
        type(value) is int and value >= 0
    )


@dataclass(frozen=True)
class ApprovedTechnicalField:
    name: str = field(repr=False)
    ordinal: int
    native_data_type: str = field(repr=False)
    max_length: int | None
    numeric_precision: int | None
    numeric_scale: int | None
    is_nullable: bool
    is_primary_key: bool
    is_unique: bool


def _validate(field_evidence, source_type):
    _require(type(field_evidence) is ApprovedTechnicalField)

    _require(_text(field_evidence.name))
    _require(_text(field_evidence.native_data_type))

    _require(
        type(field_evidence.ordinal) is int
        and field_evidence.ordinal > 0
    )

    _require(_optional_nonnegative(field_evidence.max_length))
    _require(_optional_nonnegative(field_evidence.numeric_precision))

    scale = field_evidence.numeric_scale

    _require(
        scale is None
        or (
            type(scale) is int
            and (
                -1000 <= scale <= 1000
                if source_type == "postgresql"
                else 0 <= scale <= 38
            )
        )
    )

    for flag in (
        field_evidence.is_nullable,
        field_evidence.is_primary_key,
        field_evidence.is_unique,
    ):
        _require(type(flag) is bool)


def verify_technical_field(
    *,
    approved: ApprovedTechnicalField,
    observed: DiscoveredField,
    source_type: str,
) -> None:
    """Require an exact, type-safe technical field match."""

    _require(
        type(source_type) is str
        and source_type in ("sql_server", "postgresql")
    )

    _validate(approved, source_type)

    _require(type(observed) is DiscoveredField)

    current = ApprovedTechnicalField(
        name=observed.field_name,
        ordinal=observed.ordinal_position,
        native_data_type=observed.native_data_type,
        max_length=observed.max_length,
        numeric_precision=observed.numeric_precision,
        numeric_scale=observed.numeric_scale,
        is_nullable=observed.is_nullable,
        is_primary_key=observed.is_primary_key,
        is_unique=observed.is_unique,
    )

    _validate(current, source_type)
    _require(approved == current)
