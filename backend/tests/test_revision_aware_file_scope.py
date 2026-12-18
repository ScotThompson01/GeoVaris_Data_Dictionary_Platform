"""Revision-aware file scope identity regression tests."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services.verified_file_reading import (
    acquire_verified_file,
)
from app.services.revision_aware_file_scope import (
    RevisionAwareScopeError,
    build_revision_aware_file_scope,
)


@pytest.fixture
def context(tmp_path):
    project_id = uuid4()
    source_id = uuid4()

    base = tmp_path.resolve() / "projects"
    root = base / str(project_id)

    root.mkdir(parents=True)

    source = SimpleNamespace(
        id=source_id,
        project_id=project_id,
        source_type="csv",
        connection_mode="file",
        is_active=True,
    )

    registration = SimpleNamespace(
        data_source_id=source_id,
        registered_file_name="customers.csv",
        registration_revision=1,
        is_active=True,
    )

    def capture(content=b"id,name\n1,Example\n"):
        path = root / registration.registered_file_name
        path.write_bytes(content)

        binding = FileScopeBinding(
            project_id=source.project_id,
            data_source_id=source.id,
            source_type=source.source_type,
            registered_file_name=registration.registered_file_name,
        )

        return acquire_verified_file(
            base,
            binding,
            path.name,
        )

    return source, registration, capture


def test_scope_identity_format(context):
    source, registration, capture = context

    result = build_revision_aware_file_scope(
        source, registration, capture()
    )

    assert result.scope_id.startswith("file:v2:")
    assert len(result.scope_id) == 72
    assert result.registration_revision == 1


def test_same_registration_same_identity(context):
    source, registration, capture = context
    captured = capture()

    first = build_revision_aware_file_scope(
        source, registration, captured
    )

    second = build_revision_aware_file_scope(
        source, registration, captured
    )

    assert first == second


@pytest.mark.parametrize(
    "content",
    [
        b"id,name\n2,Changed\n",
        b"id,name,status\n1,Example,ACTIVE\n",
        b"id,name\n",
    ],
)
def test_content_changes_preserve_scope(context, content):
    source, registration, capture = context

    first = build_revision_aware_file_scope(
        source, registration, capture()
    )

    second = build_revision_aware_file_scope(
        source, registration, capture(content)
    )

    assert first.scope_id == second.scope_id


def test_registration_revision_changes_scope(context):
    source, registration, capture = context
    captured = capture()

    first = build_revision_aware_file_scope(
        source, registration, captured
    )

    registration.registration_revision = 2

    second = build_revision_aware_file_scope(
        source, registration, captured
    )

    assert first.scope_id != second.scope_id


def test_return_to_previous_filename_new_scope(context):
    source, registration, capture = context

    first = build_revision_aware_file_scope(
        source, registration, capture()
    )

    registration.registered_file_name = "accounts.csv"
    registration.registration_revision = 2

    second = build_revision_aware_file_scope(
        source, registration, capture()
    )

    registration.registered_file_name = "customers.csv"
    registration.registration_revision = 3

    third = build_revision_aware_file_scope(
        source, registration, capture()
    )

    assert len({
        first.scope_id,
        second.scope_id,
        third.scope_id,
    }) == 3


@pytest.mark.parametrize(
    "revision",
    [0, -1, True, 1.5, "1", None],
)
def test_invalid_revision_rejected(context, revision):
    source, registration, capture = context
    captured = capture()

    registration.registration_revision = revision

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_inactive_registration_rejected(context):
    source, registration, capture = context
    captured = capture()

    registration.is_active = False

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_inactive_source_rejected(context):
    source, registration, capture = context
    captured = capture()

    source.is_active = False

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_missing_registration_rejected(context):
    source, registration, capture = context

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, None, capture()
        )


def test_wrong_registration_source_rejected(context):
    source, registration, capture = context
    captured = capture()

    registration.data_source_id = uuid4()

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_wrong_project_rejected(context):
    source, registration, capture = context
    captured = capture()

    source.project_id = uuid4()

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_wrong_source_identity_rejected(context):
    source, registration, capture = context
    captured = capture()

    source.id = uuid4()
    registration.data_source_id = source.id

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_changed_filename_rejected(context):
    source, registration, capture = context
    captured = capture()

    registration.registered_file_name = "other.csv"

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_wrong_captured_type_rejected(context):
    source, registration, capture = context

    captured = replace(
        capture(),
        source_type="excel",
    )

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_wrong_captured_filename_rejected(context):
    source, registration, capture = context

    captured = replace(
        capture(),
        file_name="other.csv",
    )

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_wrong_base_scope_rejected(context):
    source, registration, capture = context
    captured = capture()

    evidence = replace(
        captured.evidence,
        scope_id="file:v1:" + "0" * 64,
    )

    captured = replace(
        captured,
        evidence=evidence,
    )

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, captured
        )


def test_invalid_capture_rejected(context):
    source, registration, capture = context

    with pytest.raises(RevisionAwareScopeError):
        build_revision_aware_file_scope(
            source, registration, None
        )


def test_no_source_reopening(context):
    source, registration, capture = context
    captured = capture()

    first = build_revision_aware_file_scope(
        source, registration, captured
    )

    captured.evidence.resolved_path.unlink()

    second = build_revision_aware_file_scope(
        source, registration, captured
    )

    assert first.scope_id == second.scope_id


def test_identity_hides_filename_and_path(context):
    source, registration, capture = context
    captured = capture()

    result = build_revision_aware_file_scope(
        source, registration, captured
    )

    assert registration.registered_file_name not in result.scope_id

    assert str(
        captured.evidence.resolved_path
    ) not in repr(result)


def test_sanitized_failure(context):
    source, registration, capture = context
    captured = capture()

    registration.registered_file_name = (
        "SYNTHETIC_PRIVATE_VALUE.csv"
    )

    with pytest.raises(RevisionAwareScopeError) as exc:
        build_revision_aware_file_scope(
            source, registration, captured
        )

    assert str(exc.value) == (
        "Trusted file scope could not be established."
    )

    assert exc.value.__suppress_context__ is True
