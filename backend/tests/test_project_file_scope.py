"""Security tests for project-specific file scope isolation."""

import os
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services import project_file_scope
from app.services.project_file_scope import (
    ProjectFileScopeError,
    inspect_project_file_scope,
    resolve_project_file_root,
)


@pytest.fixture
def registered_project(tmp_path):
    base = tmp_path.resolve() / "projects"
    base.mkdir()

    project_id = uuid4()
    root = base / str(project_id)
    root.mkdir()

    source = root / "customers.csv"
    source.write_text(
        "id,name\n1,Example\n",
        encoding="utf-8",
    )

    binding = FileScopeBinding(
        project_id=project_id,
        data_source_id=uuid4(),
        source_type="csv",
        registered_file_name=source.name,
    )

    return base, root, source, binding


def test_resolve_assigned_project(registered_project):
    base, root, _, binding = registered_project

    assert resolve_project_file_root(
        base,
        binding.project_id,
    ) == root


def test_registered_file_accepted(registered_project):
    base, _, source, binding = registered_project

    evidence = inspect_project_file_scope(
        base,
        binding,
        source.name,
    )

    assert evidence.resolved_path == source
    assert evidence.scope_id.startswith("file:v1:")


def test_repeated_inspection_is_stable(registered_project):
    base, _, source, binding = registered_project

    first = inspect_project_file_scope(
        base, binding, source.name
    )

    second = inspect_project_file_scope(
        base, binding, source.name
    )

    assert first == second


def test_identical_names_in_separate_projects(
    registered_project,
):
    base, _, source, binding = registered_project

    other_id = uuid4()
    other_root = base / str(other_id)
    other_root.mkdir()

    other_file = other_root / source.name
    other_file.write_text(
        "id,status\n2,ACTIVE\n",
        encoding="utf-8",
    )

    other_binding = replace(
        binding,
        project_id=other_id,
        data_source_id=uuid4(),
    )

    first = inspect_project_file_scope(
        base, binding, source.name
    )

    second = inspect_project_file_scope(
        base, other_binding, other_file.name
    )

    assert first.resolved_path != second.resolved_path
    assert first.scope_id != second.scope_id


def test_other_project_file_not_accessible(
    registered_project,
):
    base, _, source, binding = registered_project

    other_root = base / str(uuid4())
    other_root.mkdir()

    other_file = other_root / "restricted.csv"
    other_file.write_text(
        "id\n1\n",
        encoding="utf-8",
    )

    altered = replace(
        binding,
        registered_file_name=other_file.name,
    )

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, altered, other_file.name
        )

    assert source.exists()
    assert other_file.exists()


def test_filename_substitution_rejected(
    registered_project,
):
    base, root, _, binding = registered_project

    other = root / "other.csv"
    other.write_text("id\n2\n", encoding="utf-8")

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, binding, other.name
        )


@pytest.mark.parametrize(
    "name",
    [
        "../customers.csv",
        "..\\customers.csv",
        "/customers.csv",
        "C:\\customers.csv",
        "customers.csv:stream",
        " customers.csv",
        "customers.csv.",
        "",
        ".",
        "..",
        "CON.csv",
        "NUL.csv",
        "invalid?.csv",
        "invalid*.csv",
        "invalid\x00.csv",
        "invalid\n.csv",
    ],
)
def test_invalid_registered_names_rejected(
    registered_project,
    name,
):
    base, _, _, binding = registered_project

    altered = replace(
        binding,
        registered_file_name=name,
    )

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, altered, name
        )


@pytest.mark.parametrize(
    "project_id",
    [
        None,
        "../other-project",
        "not-a-uuid",
        123,
    ],
)
def test_invalid_project_identity(
    registered_project,
    project_id,
):
    base, _, _, _ = registered_project

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            base, project_id
        )


def test_invalid_data_source_identity(
    registered_project,
):
    base, _, source, binding = registered_project

    altered = replace(
        binding,
        data_source_id="not-a-uuid",
    )

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, altered, source.name
        )


def test_invalid_binding(registered_project):
    base, _, source, _ = registered_project

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, None, source.name
        )


def test_missing_base_directory(registered_project):
    base, _, _, binding = registered_project

    missing = base.parent / "missing"

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            missing, binding.project_id
        )

    assert not missing.exists()


def test_missing_project_directory(registered_project):
    base, _, _, _ = registered_project

    missing_id = uuid4()

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            base, missing_id
        )

    assert not (base / str(missing_id)).exists()


def test_relative_base_directory(registered_project):
    _, _, _, binding = registered_project

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            Path("projects"),
            binding.project_id,
        )


def test_base_directory_is_file(registered_project):
    _, _, source, binding = registered_project

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            source, binding.project_id
        )


def test_project_directory_is_file(registered_project):
    base, _, _, _ = registered_project

    project_id = uuid4()
    invalid = base / str(project_id)
    invalid.write_text("not a directory", encoding="utf-8")

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            base, project_id
        )


def test_missing_registered_file(registered_project):
    base, _, source, binding = registered_project

    source.unlink()

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, binding, source.name
        )

    assert not source.exists()


def test_registered_file_is_directory(
    registered_project,
):
    base, _, source, binding = registered_project

    source.unlink()
    source.mkdir()

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, binding, source.name
        )


def test_base_directory_symlink_rejected(
    registered_project,
):
    base, _, _, binding = registered_project

    alias = base.parent / "alias"
    alias.symlink_to(base, target_is_directory=True)

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            alias, binding.project_id
        )


def test_project_directory_symlink_rejected(
    registered_project,
):
    base, root, _, _ = registered_project

    other_id = uuid4()
    alias = base / str(other_id)
    alias.symlink_to(root, target_is_directory=True)

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            base, other_id
        )


def test_parent_directory_alias_rejected(
    registered_project,
):
    base, _, _, binding = registered_project

    alias = base.parent / "parent-alias"
    alias.symlink_to(
        base.parent,
        target_is_directory=True,
    )

    with pytest.raises(ProjectFileScopeError):
        resolve_project_file_root(
            alias / base.name,
            binding.project_id,
        )


def test_cross_project_file_symlink_rejected(
    registered_project,
):
    base, _, source, binding = registered_project

    other_root = base / str(uuid4())
    other_root.mkdir()

    other = other_root / source.name
    other.write_text("id\n2\n", encoding="utf-8")

    source.unlink()
    source.symlink_to(other)

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, binding, source.name
        )


def test_same_project_file_symlink_rejected(
    registered_project,
):
    base, root, source, binding = registered_project

    other = root / "other.csv"
    other.write_text("id\n2\n", encoding="utf-8")

    source.unlink()
    source.symlink_to(other)

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, binding, source.name
        )


def test_cross_project_hard_link_rejected(
    registered_project,
):
    base, _, source, binding = registered_project

    other_root = base / str(uuid4())
    other_root.mkdir()

    other = other_root / source.name
    os.link(source, other)

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, binding, source.name
        )


def test_same_project_hard_link_rejected(
    registered_project,
):
    base, root, source, binding = registered_project

    os.link(source, root / "alias.csv")

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, binding, source.name
        )


def test_wrong_file_type_rejected(
    registered_project,
):
    base, _, source, binding = registered_project

    altered = replace(
        binding,
        source_type="excel",
    )

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, altered, source.name
        )


def test_excel_scope_accepted(registered_project):
    base, root, _, binding = registered_project

    workbook = root / "customers.xlsx"
    workbook.write_bytes(b"synthetic scope placeholder")

    altered = replace(
        binding,
        source_type="excel",
        registered_file_name=workbook.name,
    )

    evidence = inspect_project_file_scope(
        base, altered, workbook.name
    )

    assert evidence.resolved_path == workbook


def test_content_change_during_inspection_rejected(
    registered_project,
    monkeypatch,
):
    base, _, source, binding = registered_project

    original = project_file_scope.inspect_file_scope

    def changing_inspection(*args, **kwargs):
        evidence = original(*args, **kwargs)

        source.write_text(
            "id,name,status\n1,Example,ACTIVE\n",
            encoding="utf-8",
        )

        return evidence

    monkeypatch.setattr(
        project_file_scope,
        "inspect_file_scope",
        changing_inspection,
    )

    with pytest.raises(
        ProjectFileScopeError,
        match="identity changed",
    ):
        inspect_project_file_scope(
            base, binding, source.name
        )


def test_file_replacement_during_inspection_rejected(
    registered_project,
    monkeypatch,
):
    base, root, source, binding = registered_project

    original = project_file_scope.inspect_file_scope

    replacement = root / "replacement.csv"
    replacement.write_bytes(source.read_bytes())

    def replacing_inspection(*args, **kwargs):
        evidence = original(*args, **kwargs)
        replacement.replace(source)
        return evidence

    monkeypatch.setattr(
        project_file_scope,
        "inspect_file_scope",
        replacing_inspection,
    )

    with pytest.raises(ProjectFileScopeError):
        inspect_project_file_scope(
            base, binding, source.name
        )


def test_filesystem_errors_are_sanitized(
    registered_project,
    monkeypatch,
):
    base, _, source, binding = registered_project

    def failing_inspection(*args, **kwargs):
        raise OSError(
            "SENSITIVE_INTERNAL_PATH"
        )

    monkeypatch.setattr(
        project_file_scope,
        "inspect_file_scope",
        failing_inspection,
    )

    with pytest.raises(ProjectFileScopeError) as exc:
        inspect_project_file_scope(
            base, binding, source.name
        )

    assert "SENSITIVE_INTERNAL_PATH" not in str(exc.value)
    assert str(base) not in str(exc.value)


def test_inspection_does_not_modify_source(
    registered_project,
):
    base, root, source, binding = registered_project

    before_content = source.read_bytes()
    before_stat = source.stat()
    before_entries = sorted(root.iterdir())

    inspect_project_file_scope(
        base, binding, source.name
    )

    after_stat = source.stat()

    assert source.read_bytes() == before_content
    assert before_stat.st_size == after_stat.st_size
    assert before_stat.st_mtime_ns == after_stat.st_mtime_ns
    assert before_stat.st_ctime_ns == after_stat.st_ctime_ns
    assert sorted(root.iterdir()) == before_entries
