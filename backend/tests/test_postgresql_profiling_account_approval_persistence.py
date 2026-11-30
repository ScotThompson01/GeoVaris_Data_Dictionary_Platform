"""Offline security contract for PostgreSQL profiling account approvals.

These tests do not connect to a database or execute migrations.
PostgreSQL DDL compilation is not a substitute for integration testing.
"""

import ast
from pathlib import Path

import pytest
from sqlalchemy import CheckConstraint
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateIndex, CreateTable

from app.models.postgresql_profiling_account_approval import (
    PostgreSQLProfilingAccountApprovalRecord,
)


BACKEND = Path(__file__).resolve().parents[1]

TABLE_NAME = "postgresql_profiling_account_approvals"

MODEL_NAME = "PostgreSQLProfilingAccountApprovalRecord"

MODEL_MODULE = (
    "app.models.postgresql_profiling_account_approval"
)

MIGRATION_PATH = (
    BACKEND
    / "alembic"
    / "versions"
    / "0028_create_postgresql_profiling_account_approvals.py"
)

EXPECTED_COLUMNS = {
    "id",
    "data_source_id",
    "connection_revision",
    "username",
    "approved_by_user_id",
    "approved_at",
    "revoked_by_user_id",
    "revoked_at",
}


def approval_table():
    return PostgreSQLProfilingAccountApprovalRecord.__table__


def normalized_sql(value):
    return " ".join(str(value).split())


def active_approval_index():
    indexes = [
        index
        for index in approval_table().indexes
        if index.name == "uq_pg_profile_account_active"
    ]

    assert len(indexes) == 1

    return indexes[0]


def migration_tree():
    assert MIGRATION_PATH.is_file(), (
        "Expected account approval migration is missing."
    )

    return ast.parse(
        MIGRATION_PATH.read_text(encoding="utf-8-sig")
    )


def migration_function(name):
    functions = [
        node
        for node in migration_tree().body
        if isinstance(node, ast.FunctionDef)
        and node.name == name
    ]

    assert len(functions) == 1

    return functions[0]


def migration_assignment(name):
    for node in migration_tree().body:
        if isinstance(node, ast.Assign):
            if any(
                isinstance(target, ast.Name)
                and target.id == name
                for target in node.targets
            ):
                return ast.literal_eval(node.value)

        elif isinstance(node, ast.AnnAssign):
            if (
                isinstance(node.target, ast.Name)
                and node.target.id == name
            ):
                return ast.literal_eval(node.value)

    pytest.fail(f"Migration assignment missing: {name}")


def migration_operations(name):
    function = migration_function(name)

    calls = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "op"
    ]

    return sorted(
        calls,
        key=lambda node: (
            node.lineno,
            node.col_offset,
        ),
    )


def validate_username(value):
    from app.services.postgresql_profiling_account_approval import (
        validate_postgresql_profiling_account_username,
    )

    return validate_postgresql_profiling_account_username(
        value
    )


def test_approval_table_has_expected_name():
    assert approval_table().name == TABLE_NAME


def test_approval_table_has_only_nonsecret_columns():
    assert set(approval_table().columns.keys()) == (
        EXPECTED_COLUMNS
    )


def test_approval_primary_key_is_record_identity():
    assert list(
        approval_table().primary_key.columns.keys()
    ) == ["id"]


@pytest.mark.parametrize(
    "column_name",
    [
        "id",
        "data_source_id",
        "connection_revision",
        "username",
        "approved_by_user_id",
        "approved_at",
    ],
)
def test_required_columns_are_nonnullable(column_name):
    assert approval_table().c[column_name].nullable is False


@pytest.mark.parametrize(
    "column_name",
    [
        "revoked_by_user_id",
        "revoked_at",
    ],
)
def test_revocation_columns_are_nullable(column_name):
    assert approval_table().c[column_name].nullable is True


@pytest.mark.parametrize(
    "column_name",
    [
        "approved_at",
        "revoked_at",
    ],
)
def test_approval_timestamps_are_timezone_aware(column_name):
    assert approval_table().c[column_name].type.timezone is True


def test_approval_timestamp_has_server_default():
    assert (
        approval_table().c.approved_at.server_default
        is not None
    )


@pytest.mark.parametrize(
    ("column_name", "target"),
    [
        (
            "data_source_id",
            "postgresql_connection_identities.data_source_id",
        ),
        (
            "approved_by_user_id",
            "users.id",
        ),
        (
            "revoked_by_user_id",
            "users.id",
        ),
    ],
)
def test_foreign_keys_restrict_history_deletion(
    column_name,
    target,
):
    foreign_keys = list(
        approval_table().c[column_name].foreign_keys
    )

    assert len(foreign_keys) == 1

    foreign_key = foreign_keys[0]

    assert foreign_key.target_fullname == target
    assert foreign_key.ondelete == "RESTRICT"


def test_exactly_three_foreign_keys():
    assert len(approval_table().foreign_keys) == 3


def test_positive_connection_revision_constraint():
    constraints = {
        constraint.name: normalized_sql(
            constraint.sqltext
        )
        for constraint in approval_table().constraints
        if isinstance(constraint, CheckConstraint)
    }

    assert constraints[
        "ck_pg_profile_account_revision"
    ] == "connection_revision > 0"


def test_revocation_consistency_constraint():
    constraints = {
        constraint.name: normalized_sql(
            constraint.sqltext
        )
        for constraint in approval_table().constraints
        if isinstance(constraint, CheckConstraint)
    }

    expression = constraints[
        "ck_pg_profile_account_revocation"
    ]

    assert "revoked_at IS NULL" in expression
    assert "revoked_by_user_id IS NULL" in expression
    assert "revoked_at IS NOT NULL" in expression
    assert "revoked_by_user_id IS NOT NULL" in expression
    assert "revoked_at >= approved_at" in expression


def test_postgresql_username_uses_explicit_c_collation():
    ddl = str(
        CreateTable(approval_table()).compile(
            dialect=postgresql.dialect()
        )
    )

    assert 'COLLATE "C"' in ddl


def test_postgresql_username_has_utf8_byte_limit():
    ddl = normalized_sql(
        CreateTable(approval_table()).compile(
            dialect=postgresql.dialect()
        )
    ).lower()

    assert "octet_length" in ddl
    assert "63" in ddl
    assert "username" in ddl


def test_sqlite_ddl_does_not_require_postgresql_collation():
    ddl = str(
        CreateTable(approval_table()).compile(
            dialect=sqlite.dialect()
        )
    )

    assert 'COLLATE "C"' not in ddl


def test_sqlite_ddl_does_not_require_postgresql_byte_function():
    ddl = str(
        CreateTable(approval_table()).compile(
            dialect=sqlite.dialect()
        )
    ).lower()

    assert "octet_length" not in ddl


def test_active_approval_index_is_unique():
    assert active_approval_index().unique is True


def test_active_approval_index_has_exact_identity_columns():
    assert list(
        active_approval_index().columns.keys()
    ) == [
        "data_source_id",
        "connection_revision",
        "username",
    ]


@pytest.mark.parametrize(
    "dialect",
    [
        postgresql.dialect(),
        sqlite.dialect(),
    ],
)
def test_active_approval_index_excludes_revoked_history(
    dialect,
):
    ddl = normalized_sql(
        CreateIndex(active_approval_index()).compile(
            dialect=dialect
        )
    )

    assert "CREATE UNIQUE INDEX" in ddl
    assert "WHERE revoked_at IS NULL" in ddl


@pytest.mark.parametrize(
    "username",
    [
        "readonly_user",
        "READONLY_USER",
        "ReadOnly_User",
        "a",
        "a" * 63,
        "\u00e9" * 31 + "a",
        "\U0001f600" * 15 + "abc",
        " readonly_user",
        "readonly_user ",
        "read only user",
        "quoted-user",
    ],
)
def test_valid_username_is_preserved_exactly(username):
    assert validate_username(username) == username


@pytest.mark.parametrize(
    "username",
    [
        None,
        True,
        False,
        123,
        b"readonly_user",
        [],
        {},
        "",
        " ",
        "   ",
        "\t",
        "\r\n",
        "\u00a0",
        "\u2003",
        "\x00",
        "readonly\x00user",
        "a" * 64,
        "\u00e9" * 32,
        "\U0001f600" * 16,
        "\ud800",
        "\udfff",
    ],
)
def test_invalid_username_is_rejected(username):
    from app.services.postgresql_profiling_account_approval import (
        PostgreSQLProfilingAccountApprovalError,
    )

    with pytest.raises(
        PostgreSQLProfilingAccountApprovalError
    ):
        validate_username(username)


def test_username_validation_error_is_sanitized():
    from app.services.postgresql_profiling_account_approval import (
        PostgreSQLProfilingAccountApprovalError,
    )

    marker = "synthetic_sensitive_username_marker"

    with pytest.raises(
        PostgreSQLProfilingAccountApprovalError
    ) as captured:
        validate_username(marker * 3)

    assert marker not in str(captured.value)
    assert marker not in repr(captured.value)


@pytest.mark.parametrize(
    "registry",
    [
        "app/db/base.py",
        "app/models/__init__.py",
    ],
)
def test_model_is_explicitly_registered(registry):
    path = BACKEND / registry

    tree = ast.parse(
        path.read_text(encoding="utf-8-sig")
    )

    imports = [
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and node.module == MODEL_MODULE
    ]

    assert any(
        alias.name == MODEL_NAME
        for node in imports
        for alias in node.names
    )


def test_migration_revision_is_0028():
    assert migration_assignment("revision") == "0028"


def test_migration_follows_0027():
    assert migration_assignment("down_revision") == "0027"


def test_migration_creates_only_approval_table():
    operations = migration_operations("upgrade")

    tables = [
        ast.literal_eval(call.args[0])
        for call in operations
        if call.func.attr == "create_table"
    ]

    assert tables == [TABLE_NAME]


def test_migration_creates_active_index_after_table():
    operations = migration_operations("upgrade")

    names = [
        call.func.attr
        for call in operations
    ]

    assert names == [
        "create_table",
        "create_index",
    ]

    index = operations[1]

    assert ast.literal_eval(index.args[0]) == (
        "uq_pg_profile_account_active"
    )

    assert ast.literal_eval(index.args[1]) == TABLE_NAME


def test_migration_has_no_automatic_approval_backfill():
    operations = migration_operations("upgrade")

    forbidden = {
        "execute",
        "bulk_insert",
        "get_bind",
        "drop_table",
        "drop_column",
        "alter_column",
    }

    assert not any(
        call.func.attr in forbidden
        for call in operations
    )


def test_migration_does_not_import_application_models():
    for node in ast.walk(migration_tree()):
        if isinstance(node, ast.ImportFrom):
            assert not (
                node.module
                and node.module.startswith("app.")
            )

        elif isinstance(node, ast.Import):
            assert not any(
                alias.name.startswith("app.")
                for alias in node.names
            )


def test_migration_downgrade_reverses_dependency_order():
    operations = migration_operations("downgrade")

    assert [
        call.func.attr
        for call in operations
    ] == [
        "drop_index",
        "drop_table",
    ]

    assert ast.literal_eval(
        operations[0].args[0]
    ) == "uq_pg_profile_account_active"

    assert ast.literal_eval(
        operations[1].args[0]
    ) == TABLE_NAME


# Frozen inventory from Python 3.12 / Unicode 15.0.
# A future runtime change must trigger an explicit contract review.
POSTGRESQL_USERNAME_WHITESPACE_CODEPOINTS = (
    9, 10, 11, 12, 13,
    28, 29, 30, 31, 32,
    133, 160, 5760,
    8192, 8193, 8194, 8195,
    8196, 8197, 8198, 8199,
    8200, 8201, 8202,
    8232, 8233, 8239,
    8287, 12288,
)


def test_username_whitespace_inventory_matches_python_runtime():
    observed = tuple(
        codepoint
        for codepoint in range(0x110000)
        if chr(codepoint).isspace()
    )

    assert observed == POSTGRESQL_USERNAME_WHITESPACE_CODEPOINTS


@pytest.mark.parametrize(
    "codepoint",
    POSTGRESQL_USERNAME_WHITESPACE_CODEPOINTS,
)
def test_every_whitespace_codepoint_is_rejected(codepoint):
    from app.services.postgresql_profiling_account_approval import (
        PostgreSQLProfilingAccountApprovalError,
    )

    with pytest.raises(PostgreSQLProfilingAccountApprovalError):
        validate_username(chr(codepoint))


@pytest.mark.parametrize(
    "codepoint",
    POSTGRESQL_USERNAME_WHITESPACE_CODEPOINTS,
)
def test_mixed_whitespace_username_is_preserved(codepoint):
    character = chr(codepoint)
    username = character + "valid_user" + character

    assert validate_username(username) == username


def test_mixed_whitespace_only_username_is_rejected():
    from app.services.postgresql_profiling_account_approval import (
        PostgreSQLProfilingAccountApprovalError,
    )

    groups = (
        POSTGRESQL_USERNAME_WHITESPACE_CODEPOINTS[:14],
        POSTGRESQL_USERNAME_WHITESPACE_CODEPOINTS[14:],
    )

    assert (
        groups[0] + groups[1]
        == POSTGRESQL_USERNAME_WHITESPACE_CODEPOINTS
    )

    for group in groups:
        username = "".join(
            chr(codepoint)
            for codepoint in group
        )

        assert len(username.encode("utf-8")) <= 63

        with pytest.raises(PostgreSQLProfilingAccountApprovalError):
            validate_username(username)


def test_postgresql_nonspace_constraint_has_exact_inventory():
    import re

    constraint = next(
        constraint
        for constraint in approval_table().constraints
        if isinstance(constraint, CheckConstraint)
        and constraint.name == "ck_pg_profile_account_username_nonspace"
    )

    expression = str(constraint.sqltext)

    observed = tuple(
        int(value)
        for value in re.findall(r"chr\((\d+)\)", expression)
    )

    assert observed == POSTGRESQL_USERNAME_WHITESPACE_CODEPOINTS
    assert expression.startswith("length(btrim(username, ")
    assert expression.endswith("))) > 0")
    assert "[:space:]" not in expression


def test_migration_nonspace_constraint_matches_model():
    constraint = next(
        constraint
        for constraint in approval_table().constraints
        if isinstance(constraint, CheckConstraint)
        and constraint.name == "ck_pg_profile_account_username_nonspace"
    )

    matches = []

    for node in ast.walk(migration_tree()):
        if not isinstance(node, ast.Call):
            continue

        if not isinstance(node.func, ast.Attribute):
            continue

        if node.func.attr != "CheckConstraint":
            continue

        for keyword in node.keywords:
            if (
                keyword.arg == "name"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value
                == "ck_pg_profile_account_username_nonspace"
            ):
                matches.append(node)

    assert len(matches) == 1

    migration_expression = ast.literal_eval(matches[0].args[0])

    assert migration_expression == str(constraint.sqltext)


def test_sqlite_ddl_omits_postgresql_nonspace_constraint():
    ddl = str(
        CreateTable(approval_table()).compile(
            dialect=sqlite.dialect()
        )
    )

    assert "ck_pg_profile_account_username_nonspace" not in ddl
    assert "btrim(" not in ddl
