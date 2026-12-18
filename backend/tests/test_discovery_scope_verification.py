"""Tests for the internal file scope verification foundation."""

from dataclasses import replace
from uuid import uuid4

import pytest

from app.services.discovery_scope_verification import (
    FileScopeBinding,
    file_evidence_matches,
    inspect_file_scope,
)


@pytest.fixture
def registered_file(tmp_path):
    path = tmp_path / "source.csv"
    path.write_text("id,name\n1,Example\n", encoding="utf-8")

    binding = FileScopeBinding(
        project_id=uuid4(),
        data_source_id=uuid4(),
        source_type="csv",
        registered_file_name=path.name,
    )

    return path, binding


def test_stable_scope(registered_file):
    path, binding = registered_file

    first = inspect_file_scope(path.parent, binding, path.name)
    second = inspect_file_scope(path.parent, binding, path.name)

    assert first.scope_id == second.scope_id
    assert file_evidence_matches(first, second)
    assert first.scope_id.startswith("file:v1:")


def test_content_update_preserves_scope(registered_file):
    path, binding = registered_file

    before = inspect_file_scope(path.parent, binding, path.name)

    path.write_text(
        "id,name,status\n1,Example,ACTIVE\n",
        encoding="utf-8",
    )

    after = inspect_file_scope(path.parent, binding, path.name)

    assert before.scope_id == after.scope_id
    assert not file_evidence_matches(before, after)


@pytest.mark.parametrize(
    "attribute",
    ["project_id", "data_source_id"],
)
def test_identity_isolation(registered_file, attribute):
    path, binding = registered_file

    first = inspect_file_scope(path.parent, binding, path.name)

    other = replace(binding, **{attribute: uuid4()})

    second = inspect_file_scope(path.parent, other, path.name)

    assert first.scope_id != second.scope_id


def test_different_file_rejected(registered_file):
    path, binding = registered_file

    other = path.parent / "other.csv"
    other.write_text("id\n1\n", encoding="utf-8")

    with pytest.raises(ValueError):
        inspect_file_scope(path.parent, binding, other.name)


@pytest.mark.parametrize(
    "name",
    [
        "../source.csv",
        "..\\source.csv",
        "/source.csv",
        "C:\\source.csv",
        "source.csv:stream",
        "",
        ".",
        "..",
        " source.csv",
        "source.csv.",
    ],
)
def test_invalid_names_rejected(registered_file, name):
    path, binding = registered_file

    with pytest.raises(ValueError):
        inspect_file_scope(
            path.parent,
            replace(binding, registered_file_name=name),
            name,
        )


def test_unsupported_source_type(registered_file):
    path, binding = registered_file

    with pytest.raises(ValueError):
        inspect_file_scope(
            path.parent,
            replace(binding, source_type="postgresql"),
            path.name,
        )


def test_wrong_extension(registered_file):
    path, binding = registered_file

    with pytest.raises(ValueError):
        inspect_file_scope(
            path.parent,
            replace(binding, source_type="excel"),
            path.name,
        )


def test_missing_file(registered_file):
    path, binding = registered_file
    path.unlink()

    with pytest.raises(FileNotFoundError):
        inspect_file_scope(path.parent, binding, path.name)


def test_directory_rejected(registered_file):
    path, binding = registered_file
    path.unlink()
    path.mkdir()

    with pytest.raises(ValueError):
        inspect_file_scope(path.parent, binding, path.name)


def test_excel_scope(tmp_path):
    path = tmp_path / "source.xlsx"
    path.write_bytes(b"synthetic placeholder")

    binding = FileScopeBinding(
        project_id=uuid4(),
        data_source_id=uuid4(),
        source_type="excel",
        registered_file_name=path.name,
    )

    evidence = inspect_file_scope(tmp_path, binding, path.name)

    assert evidence.scope_id.startswith("file:v1:")


def test_symlink_escape_rejected(tmp_path):
    root = tmp_path / "approved"
    root.mkdir()

    outside = tmp_path / "outside.csv"
    outside.write_text("id\n1\n", encoding="utf-8")

    alias = root / "source.csv"

    try:
        alias.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symbolic links unavailable.")

    binding = FileScopeBinding(
        project_id=uuid4(),
        data_source_id=uuid4(),
        source_type="csv",
        registered_file_name=alias.name,
    )

    with pytest.raises(ValueError):
        inspect_file_scope(root, binding, alias.name)


def test_scope_changes_with_registered_root(registered_file, tmp_path):
    path, binding = registered_file

    other_root = tmp_path / "other"
    other_root.mkdir()

    other_path = other_root / path.name
    other_path.write_bytes(path.read_bytes())

    first = inspect_file_scope(path.parent, binding, path.name)
    second = inspect_file_scope(other_root, binding, path.name)

    assert first.scope_id != second.scope_id
