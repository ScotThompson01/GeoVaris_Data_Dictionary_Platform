"""Aggregate Excel header resource limit regression tests."""

import pytest

from app.services import excel_header_verification as headers

from test_excel_header_verification import (
    capture,
    _members,
    _pack,
    _add_shared_strings,
    _set_scalar_header,
)


def test_default_resource_limits():
    assert headers.MAX_TOTAL_HEADER_CHARACTERS == 2_000_000
    assert headers.MAX_TOTAL_HEADER_FIELDS == 16_384


def test_character_budget_exact_limit(monkeypatch):
    monkeypatch.setattr(
        headers, "MAX_TOTAL_HEADER_CHARACTERS", 10
    )

    budget = headers._HeaderBudget()
    budget.add_characters(4)
    budget.add_characters(6)

    assert budget.characters == 10


def test_character_budget_exceeded(monkeypatch):
    monkeypatch.setattr(
        headers, "MAX_TOTAL_HEADER_CHARACTERS", 10
    )

    budget = headers._HeaderBudget()
    budget.add_characters(10)

    with pytest.raises(
        headers.ExcelHeaderVerificationError,
        match="aggregate header text limit",
    ):
        budget.add_characters(1)


def test_field_budget_exact_limit(monkeypatch):
    monkeypatch.setattr(
        headers, "MAX_TOTAL_HEADER_FIELDS", 4
    )

    budget = headers._HeaderBudget()
    budget.add_fields(2)
    budget.add_fields(2)

    assert budget.fields == 4


def test_field_budget_exceeded(monkeypatch):
    monkeypatch.setattr(
        headers, "MAX_TOTAL_HEADER_FIELDS", 4
    )

    budget = headers._HeaderBudget()
    budget.add_fields(4)

    with pytest.raises(
        headers.ExcelHeaderVerificationError,
        match="aggregate header field limit",
    ):
        budget.add_fields(1)


def test_workbook_field_limit(capture, monkeypatch):
    monkeypatch.setattr(
        headers, "MAX_TOTAL_HEADER_FIELDS", 3
    )

    with pytest.raises(
        headers.ExcelHeaderVerificationError,
        match="aggregate header field limit",
    ):
        headers.verify_excel_metadata(
            capture(_pack(_members()))
        )


def test_workbook_exact_field_limit(capture, monkeypatch):
    monkeypatch.setattr(
        headers, "MAX_TOTAL_HEADER_FIELDS", 4
    )

    evidence = headers.verify_excel_metadata(
        capture(_pack(_members()))
    )

    assert evidence.field_count == 4


def test_inline_header_budget(capture, monkeypatch):
    monkeypatch.setattr(
        headers, "MAX_TOTAL_HEADER_CHARACTERS", 5
    )

    with pytest.raises(
        headers.ExcelHeaderVerificationError,
        match="aggregate header text limit",
    ):
        headers.verify_excel_metadata(
            capture(_pack(_members()))
        )


def test_shared_string_budget(capture, monkeypatch):
    members = _members()

    _add_shared_strings(
        members, ["x" * 200]
    )

    _set_scalar_header(members, "s", "0")

    monkeypatch.setattr(
        headers, "MAX_TOTAL_HEADER_CHARACTERS", 100
    )

    with pytest.raises(
        headers.ExcelHeaderVerificationError,
        match="aggregate header text limit",
    ):
        headers.verify_excel_metadata(
            capture(_pack(members))
        )


def test_normal_workbook_accepted(capture):
    evidence = headers.verify_excel_metadata(
        capture(_pack(_members()))
    )

    assert evidence.field_count == 4
    assert evidence.object_count == 3
