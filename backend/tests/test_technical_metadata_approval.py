"""Offline regression for technical field approval comparison."""

from dataclasses import FrozenInstanceError, replace

import pytest

from app.connectors.base import DiscoveredField
from app.services.technical_metadata_approval import (
    ApprovedTechnicalField,
    TechnicalMetadataApprovalError,
    verify_technical_field,
)


@pytest.fixture
def approved():
    return ApprovedTechnicalField(
        name="customer_balance",
        ordinal=1,
        native_data_type="decimal",
        max_length=None,
        numeric_precision=18,
        numeric_scale=4,
        is_nullable=False,
        is_primary_key=False,
        is_unique=False,
    )


@pytest.fixture
def observed():
    return DiscoveredField(
        field_name="customer_balance",
        ordinal_position=1,
        native_data_type="decimal",
        normalized_data_type="numeric",
        max_length=None,
        numeric_precision=18,
        numeric_scale=4,
        is_nullable=False,
        is_primary_key=False,
        is_unique=False,
    )


def verify(approved, observed, source_type="sql_server"):
    return verify_technical_field(
        approved=approved,
        observed=observed,
        source_type=source_type,
    )


@pytest.mark.parametrize("engine", ["sql_server", "postgresql"])
def test_matching_technical_metadata(approved, observed, engine):
    assert verify(approved, observed, engine) is None


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("field_name", "different_field"),
        ("ordinal_position", 2),
        ("native_data_type", "float"),
        ("native_data_type", "DECIMAL"),
        ("max_length", 200),
        ("numeric_precision", 19),
        ("numeric_precision", None),
        ("numeric_scale", 3),
        ("numeric_scale", None),
        ("is_nullable", True),
        ("is_primary_key", True),
        ("is_unique", True),
    ],
)
def test_technical_drift_rejected(
    approved, observed, attribute, value
):
    changed = replace(observed, **{attribute: value})

    with pytest.raises(TechnicalMetadataApprovalError):
        verify(approved, changed)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("name", ""),
        ("name", " customer_balance"),
        ("name", "customer_balance\n"),
        ("name", "x" * 256),
        ("name", None),
        ("ordinal", 0),
        ("ordinal", -1),
        ("ordinal", True),
        ("ordinal", 1.0),
        ("native_data_type", ""),
        ("native_data_type", "decimal "),
        ("native_data_type", None),
        ("max_length", -1),
        ("max_length", True),
        ("numeric_precision", -1),
        ("numeric_precision", False),
        ("numeric_scale", -1),
        ("numeric_scale", 39),
        ("numeric_scale", True),
        ("is_nullable", 0),
        ("is_primary_key", 0),
        ("is_unique", 0),
        ("is_unique", None),
    ],
)
def test_invalid_approval_rejected(
    approved, observed, attribute, value
):
    invalid = replace(approved, **{attribute: value})

    with pytest.raises(TechnicalMetadataApprovalError):
        verify(invalid, observed)


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("ordinal_position", True),
        ("numeric_precision", 18.0),
        ("numeric_scale", 4.0),
        ("is_nullable", 0),
        ("is_primary_key", 0),
        ("is_unique", 0),
    ],
)
def test_equal_but_wrong_observed_type_rejected(
    approved, observed, attribute, value
):
    invalid = replace(observed, **{attribute: value})

    with pytest.raises(TechnicalMetadataApprovalError):
        verify(approved, invalid)


@pytest.mark.parametrize(
    "engine",
    ["mysql", "SQL_SERVER", "", None, True, []],
)
def test_unrecognized_source_rejected(
    approved, observed, engine
):
    with pytest.raises(TechnicalMetadataApprovalError):
        verify(approved, observed, engine)


def test_approval_is_immutable(approved):
    with pytest.raises(FrozenInstanceError):
        approved.name = "replacement"


def test_missing_approval_rejected(observed):
    with pytest.raises(TechnicalMetadataApprovalError):
        verify(None, observed)


def test_missing_observation_rejected(approved):
    with pytest.raises(TechnicalMetadataApprovalError):
        verify(approved, None)


def test_mapping_cannot_replace_typed_approval(
    approved, observed
):
    with pytest.raises(TechnicalMetadataApprovalError):
        verify(vars(approved), observed)


def test_negative_postgresql_scale_supported(
    approved, observed
):
    evidence = replace(approved, numeric_scale=-2)
    current = replace(observed, numeric_scale=-2)

    assert verify(evidence, current, "postgresql") is None


def test_negative_sqlserver_scale_rejected(
    approved, observed
):
    evidence = replace(approved, numeric_scale=-2)
    current = replace(observed, numeric_scale=-2)

    with pytest.raises(TechnicalMetadataApprovalError):
        verify(evidence, current)


def test_zero_scale_preserved(approved, observed):
    evidence = replace(approved, numeric_scale=0)
    current = replace(observed, numeric_scale=0)

    assert verify(evidence, current) is None


def test_zero_scale_differs_from_missing(approved, observed):
    evidence = replace(approved, numeric_scale=0)
    current = replace(observed, numeric_scale=None)

    with pytest.raises(TechnicalMetadataApprovalError):
        verify(evidence, current)


def test_unbounded_length_differs_from_zero(approved, observed):
    current = replace(observed, max_length=0)

    with pytest.raises(TechnicalMetadataApprovalError):
        verify(approved, current)


def test_primary_key_and_unique_can_match(
    approved, observed
):
    evidence = replace(
        approved, is_primary_key=True, is_unique=True
    )

    current = replace(
        observed, is_primary_key=True, is_unique=True
    )

    assert verify(evidence, current) is None


def test_error_does_not_disclose_field_names(
    approved, observed
):
    current = replace(
        observed, field_name="sensitive_customer_reference"
    )

    with pytest.raises(TechnicalMetadataApprovalError) as error:
        verify(approved, current)

    assert "sensitive_customer_reference" not in str(error.value)
    assert "customer_balance" not in str(error.value)


def test_approval_repr_excludes_sensitive_names(approved):
    assert "customer_balance" not in repr(approved)
    assert "decimal" not in repr(approved)


def test_matching_invalid_values_rejected(approved, observed):
    evidence = replace(approved, ordinal=True)
    current = replace(observed, ordinal_position=True)

    with pytest.raises(TechnicalMetadataApprovalError):
        verify(evidence, current)


def test_comparison_preserves_inputs(approved, observed):
    original_approval = replace(approved)
    original_observation = replace(observed)

    verify(approved, observed)

    assert approved == original_approval
    assert observed == original_observation
