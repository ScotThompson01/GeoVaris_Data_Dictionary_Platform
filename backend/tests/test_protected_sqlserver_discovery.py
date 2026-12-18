"""Tests for protected SQL Server metadata observations."""

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import SecretStr

import app.db.base

from app.services import protected_sqlserver_discovery as service


@pytest.fixture
def identity_row():
    return (
        "synthetic",
        "reader",
        "reader",
        "synthetic-server",
        "5",
        "10.20.30.8",
        1433,
        51,
        "TCP",
    )


@pytest.fixture
def identity_arguments():
    return {
        "database_name": "synthetic",
        "username": "reader",
        "address": "10.20.30.8",
        "port": 1433,
    }


def test_valid_session_identity(
    identity_row,
    identity_arguments,
):
    cursor = MagicMock()
    cursor.fetchone.return_value = identity_row

    identity = service._read_session_identity(
        cursor,
        **identity_arguments,
    )

    assert identity.principal == "reader"
    assert identity.server_ip == "10.20.30.8"
    assert identity.database_identity == "5"
    assert identity.session_id == 51


@pytest.mark.parametrize(
    "position,value",
    [
        (0, "wrong_database"),
        (1, "wrong_user"),
        (2, "wrong_login"),
        (3, None),
        (3, ""),
        (4, "invalid"),
        (4, "0"),
        (5, "192.0.2.1"),
        (6, 1434),
        (7, 0),
        (8, "Named pipe"),
    ],
)
def test_identity_mismatch(
    identity_row,
    identity_arguments,
    position,
    value,
):
    row = list(identity_row)
    row[position] = value

    cursor = MagicMock()
    cursor.fetchone.return_value = row

    with pytest.raises(
        service.ProtectedSQLServerDiscoveryError
    ):
        service._read_session_identity(
            cursor,
            **identity_arguments,
        )


def test_missing_identity(identity_arguments):
    cursor = MagicMock()
    cursor.fetchone.return_value = None

    with pytest.raises(
        service.ProtectedSQLServerDiscoveryError
    ):
        service._read_session_identity(
            cursor,
            **identity_arguments,
        )


@pytest.mark.parametrize(
    "native_type,length,expected",
    [
        ("varchar", 100, 100),
        ("nvarchar", 200, 100),
        ("nchar", 40, 20),
        ("nvarchar", -1, None),
        ("varchar", -1, None),
        ("int", 4, None),
        ("varbinary", 256, 256),
    ],
)
def test_field_length(
    native_type,
    length,
    expected,
):
    cursor = MagicMock()

    cursor.fetchmany.return_value = [
        (
            "value",
            1,
            native_type,
            length,
            0,
            0,
            True,
            0,
            0,
        )
    ]

    result = service._discover_fields(cursor, 101)

    assert result[0].max_length == expected


def test_primary_key_and_uniqueness_are_distinct():
    cursor = MagicMock()

    cursor.fetchmany.return_value = [
        ("id", 1, "int", 4, 10, 0, False, 1, 1),
        ("part", 2, "int", 4, 10, 0, False, 1, 0),
    ]

    fields = service._discover_fields(cursor, 101)

    assert fields[0].is_primary_key
    assert fields[0].is_unique

    assert fields[1].is_primary_key
    assert not fields[1].is_unique

    query = cursor.execute.call_args.args[0]

    assert "i.has_filter = 0" in query
    assert "keys_only.key_ordinal > 0" in query
    assert "ic.key_ordinal > 0" in query


def test_duplicate_fields_rejected():
    cursor = MagicMock()

    row = (
        "id", 1, "int", 4, 10, 0, False, 1, 1
    )

    cursor.fetchmany.return_value = [row, row]

    with pytest.raises(
        service.ProtectedSQLServerDiscoveryError
    ):
        service._discover_fields(cursor, 101)


def test_empty_fields_rejected():
    cursor = MagicMock()
    cursor.fetchmany.return_value = []

    with pytest.raises(
        service.ProtectedSQLServerDiscoveryError
    ):
        service._discover_fields(cursor, 101)


def test_object_and_field_discovery():
    cursor = MagicMock()

    cursor.fetchmany.side_effect = [
        [
            ("dbo", "customers", "U", 101),
            ("dbo", "customer_view", "V", 102),
        ],
        [
            ("id", 1, "int", 4, 10, 0, False, 1, 1),
            (
                "name", 2, "nvarchar", 200,
                0, 0, False, 0, 0
            ),
        ],
        [
            ("id", 1, "int", 4, 10, 0, False, 0, 0),
        ],
    ]

    result = service._discover_metadata(cursor)

    assert len(result) == 2
    assert result[0].object_type == "table"
    assert result[1].object_type == "view"
    assert len(result[0].fields) == 2
    assert result[0].fields[1].max_length == 100


def test_duplicate_object_rejected():
    cursor = MagicMock()

    cursor.fetchmany.side_effect = [
        [
            ("dbo", "customers", "U", 101),
            ("dbo", "customers", "U", 101),
        ],
        [
            ("id", 1, "int", 4, 10, 0, False, 1, 1),
        ],
    ]

    with pytest.raises(
        service.ProtectedSQLServerDiscoveryError
    ):
        service._discover_metadata(cursor)


def test_object_limit():
    cursor = MagicMock()

    cursor.fetchmany.return_value = [
        ("dbo", "customers", "U", 101)
    ] * 3

    with patch.object(service, "MAX_OBJECTS", 2):
        with pytest.raises(
            service.ProtectedSQLServerDiscoveryError
        ):
            service._discover_metadata(cursor)


@pytest.fixture
def environment():
    source_id = uuid4()

    source = SimpleNamespace(
        id=source_id,
        project_id=uuid4(),
        is_active=True,
        source_type="sql_server",
        connection_mode="database",
    )

    registration = SimpleNamespace(
        data_source_id=source_id,
        host="sql-test",
        port=1433,
        database_name="synthetic",
        connection_revision=1,
        is_verified=True,
        verified_at=datetime.now(timezone.utc),
        verified_trust_sha256="a" * 64,
    )

    db = MagicMock()

    db.get_bind.return_value.dialect.name = "postgresql"

    db.execute.return_value.scalar_one_or_none.side_effect = [
        source,
        registration,
    ]

    arguments = {
        "user_id": uuid4(),
        "data_source_id": source_id,
        "username": "reader",
        "password": SecretStr("synthetic-password"),
        "policy": service.SQLServerDeploymentPolicy(
            enabled=True,
            allowed_destinations="sql-test:1433",
            allowed_ip_networks="10.20.30.0/24",
            certificate_path=Path("/private/server.pem"),
        ),
    }

    return db, source, registration, arguments


def test_protected_observation(
    environment,
    identity_row,
):
    db, source, registration, arguments = environment

    connection = MagicMock()
    cursor = connection.cursor.return_value

    cursor.fetchone.side_effect = [
        identity_row,
        identity_row,
    ]

    cursor.fetchmany.side_effect = [
        [("dbo", "customers", "U", 101)],
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
        [("dbo", "customers", "U", 101)],
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
    ]

    @contextmanager
    def protected_connection(**kwargs):
        assert kwargs["host"] == "sql-test"
        assert kwargs["verified_trust_sha256"] == "a" * 64
        yield connection, "10.20.30.8"

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
        ) as authorize,
        patch.object(
            service,
            "open_protected_sqlserver_connection",
            side_effect=protected_connection,
        ) as open_connection,
    ):
        result = service.observe_protected_sqlserver(
            db,
            **arguments,
        )

    assert result.history_eligible is False
    assert result.connection_revision == 1
    assert len(result.objects) == 1

    authorize.assert_called_once_with(
        db,
        user_id=arguments["user_id"],
        project_id=source.project_id,
    )

    open_connection.assert_called_once()
    connection.cursor.assert_called_once()
    cursor.close.assert_called_once()

    db.commit.assert_not_called()
    db.add.assert_not_called()

    assert "synthetic-password" not in repr(result)

    queries = [
        call.args[0]
        for call in cursor.execute.call_args_list
    ]

    assert not any(
        "READ UNCOMMITTED" in query
        for query in queries
    )


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("is_active", False),
        ("source_type", "postgresql"),
        ("connection_mode", "file"),
    ],
)
def test_invalid_source(
    environment,
    attribute,
    value,
):
    db, source, registration, arguments = environment

    setattr(source, attribute, value)

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
        ),
        patch.object(
            service,
            "open_protected_sqlserver_connection",
        ) as open_connection,
    ):
        with pytest.raises(
            service.ProtectedSQLServerDiscoveryError
        ):
            service.observe_protected_sqlserver(
                db,
                **arguments,
            )

        open_connection.assert_not_called()


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("is_verified", False),
        ("verified_at", None),
        ("verified_trust_sha256", "invalid"),
        ("connection_revision", 0),
    ],
)
def test_invalid_registration(
    environment,
    attribute,
    value,
):
    db, source, registration, arguments = environment

    setattr(registration, attribute, value)

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
        ),
        patch.object(
            service,
            "open_protected_sqlserver_connection",
        ) as open_connection,
    ):
        with pytest.raises(
            service.ProtectedSQLServerDiscoveryError
        ):
            service.observe_protected_sqlserver(
                db,
                **arguments,
            )

        open_connection.assert_not_called()


def test_authorization_failure_before_connection(
    environment,
):
    db, source, registration, arguments = environment

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
            side_effect=PermissionError("denied"),
        ),
        patch.object(
            service,
            "open_protected_sqlserver_connection",
        ) as open_connection,
    ):
        with pytest.raises(PermissionError):
            service.observe_protected_sqlserver(
                db,
                **arguments,
            )

        open_connection.assert_not_called()


def test_sqlite_platform_rejected(environment):
    db, source, registration, arguments = environment

    db.get_bind.return_value.dialect.name = "sqlite"

    with pytest.raises(
        service.ProtectedSQLServerDiscoveryError
    ):
        service.observe_protected_sqlserver(
            db,
            **arguments,
        )

    db.execute.assert_not_called()


def test_session_change_rejected(
    environment,
    identity_row,
):
    db, source, registration, arguments = environment

    connection = MagicMock()
    cursor = connection.cursor.return_value

    changed = list(identity_row)
    changed[7] = 52

    cursor.fetchone.side_effect = [
        identity_row,
        changed,
    ]

    cursor.fetchmany.return_value = []

    @contextmanager
    def protected_connection(**kwargs):
        yield connection, "10.20.30.8"

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
        ),
        patch.object(
            service,
            "open_protected_sqlserver_connection",
            side_effect=protected_connection,
        ),
    ):
        with pytest.raises(
            service.ProtectedSQLServerDiscoveryError
        ):
            service.observe_protected_sqlserver(
                db,
                **arguments,
            )

    cursor.close.assert_called_once()
    db.commit.assert_not_called()


def test_connection_failure_is_sanitized(environment):
    db, source, registration, arguments = environment

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
        ),
        patch.object(
            service,
            "open_protected_sqlserver_connection",
            side_effect=RuntimeError("synthetic-password"),
        ),
    ):
        with pytest.raises(
            service.ProtectedSQLServerDiscoveryError
        ) as error:
            service.observe_protected_sqlserver(
                db,
                **arguments,
            )

    assert "synthetic-password" not in str(error.value)
    db.commit.assert_not_called()


def test_wp6_stable_metadata_accepts_matching_observations():
    cursor = MagicMock()
    objects = [("dbo", "customers", "U", 101)]
    fields = [("id", 1, "int", 4, 10, 0, False, 1, 1)]

    cursor.fetchmany.side_effect = [
        objects, fields, objects, fields,
    ]

    result = service._read_stable_metadata(cursor)

    assert len(result) == 1
    assert result[0].object_name == "customers"
    assert result[0].native_object_id == 101
    assert cursor.fetchmany.call_count == 4


def test_wp6_stable_metadata_accepts_empty_observations():
    cursor = MagicMock()
    cursor.fetchmany.side_effect = [[], []]

    assert service._read_stable_metadata(cursor) == ()
    assert cursor.fetchmany.call_count == 2


def test_wp6_stable_metadata_rejects_removed_object():
    cursor = MagicMock()
    cursor.fetchmany.side_effect = [
        [("dbo", "customers", "U", 101)],
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
        [],
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_stable_metadata(cursor)


def test_wp6_stable_metadata_rejects_added_object():
    cursor = MagicMock()
    cursor.fetchmany.side_effect = [
        [],
        [("dbo", "customers", "U", 101)],
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_stable_metadata(cursor)


@pytest.mark.parametrize(
    "changed_object",
    [
        ("dbo", "customers", "U", 102),
        ("dbo", "accounts", "U", 101),
        ("sales", "customers", "U", 101),
        ("dbo", "customers", "V", 101),
    ],
)
def test_wp6_stable_metadata_rejects_object_drift(changed_object):
    cursor = MagicMock()
    fields = [("id", 1, "int", 4, 10, 0, False, 1, 1)]

    cursor.fetchmany.side_effect = [
        [("dbo", "customers", "U", 101)],
        fields,
        [changed_object],
        fields,
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_stable_metadata(cursor)


@pytest.mark.parametrize(
    "changed_field",
    [
        ("customer_id", 1, "int", 4, 10, 0, False, 1, 1),
        ("id", 2, "int", 4, 10, 0, False, 1, 1),
        ("id", 1, "bigint", 8, 19, 0, False, 1, 1),
        ("id", 1, "int", 4, 10, 0, True, 1, 1),
        ("id", 1, "int", 4, 10, 0, False, 0, 1),
        ("id", 1, "int", 4, 10, 0, False, 1, 0),
    ],
)
def test_wp6_stable_metadata_rejects_field_drift(changed_field):
    cursor = MagicMock()
    objects = [("dbo", "customers", "U", 101)]

    cursor.fetchmany.side_effect = [
        objects,
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
        objects,
        [changed_field],
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_stable_metadata(cursor)


def test_wp6_stable_metadata_rejects_added_field():
    cursor = MagicMock()
    objects = [("dbo", "customers", "U", 101)]
    original = ("id", 1, "int", 4, 10, 0, False, 1, 1)
    added = ("status", 2, "int", 4, 10, 0, True, 0, 0)

    cursor.fetchmany.side_effect = [
        objects, [original],
        objects, [original, added],
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_stable_metadata(cursor)


def test_wp6_stable_metadata_rejects_removed_field():
    cursor = MagicMock()
    objects = [("dbo", "customers", "U", 101)]
    original = ("id", 1, "int", 4, 10, 0, False, 1, 1)
    removed = ("status", 2, "int", 4, 10, 0, True, 0, 0)

    cursor.fetchmany.side_effect = [
        objects, [original, removed],
        objects, [original],
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_stable_metadata(cursor)


def _wp6_observe_destination(
    environment,
    identity_row,
    *,
    approved_address,
    observed_address,
):
    db, source, registration, arguments = environment

    connection = MagicMock()
    cursor = connection.cursor.return_value

    row = list(identity_row)
    row[5] = observed_address

    cursor.fetchone.side_effect = [
        tuple(row),
        tuple(row),
    ]

    cursor.fetchmany.side_effect = [[], []]

    @contextmanager
    def protected_connection(**kwargs):
        yield connection, approved_address

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
        ),
        patch.object(
            service,
            "open_protected_sqlserver_connection",
            side_effect=protected_connection,
        ),
    ):
        return service.observe_protected_sqlserver(
            db,
            **arguments,
        )


def test_wp6_approved_ip_ipv4(environment, identity_row):
    result = _wp6_observe_destination(
        environment,
        identity_row,
        approved_address="10.20.30.8",
        observed_address="10.20.30.8",
    )

    assert result.approved_ip == "10.20.30.8"
    assert result.identity.server_ip == "10.20.30.8"
    assert result.history_eligible is False


def test_wp6_approved_ip_ipv6(environment, identity_row):
    result = _wp6_observe_destination(
        environment,
        identity_row,
        approved_address="2001:0db8:0000:0000:0000:0000:0000:0008",
        observed_address="2001:db8::8",
    )

    assert result.approved_ip == "2001:db8::8"
    assert result.identity.server_ip == "2001:db8::8"


def test_wp6_approved_ip_redacted_repr(environment, identity_row):
    result = _wp6_observe_destination(
        environment,
        identity_row,
        approved_address="10.20.30.8",
        observed_address="10.20.30.8",
    )

    assert result.approved_ip not in repr(result)
    assert result.identity.server_ip not in repr(result.identity)


def test_wp6_approved_ip_immutable(environment, identity_row):
    from dataclasses import FrozenInstanceError

    result = _wp6_observe_destination(
        environment,
        identity_row,
        approved_address="10.20.30.8",
        observed_address="10.20.30.8",
    )

    with pytest.raises(FrozenInstanceError):
        result.approved_ip = "10.20.30.9"


@pytest.mark.parametrize(
    "approved,observed",
    [
        ("10.20.30.8", "10.20.30.9"),
        ("2001:db8::8", "2001:db8::9"),
        ("10.20.30.8", "2001:db8::8"),
        ("invalid-destination", "10.20.30.8"),
        ("10.20.30.8", "invalid-session-address"),
        ("", "10.20.30.8"),
        (None, "10.20.30.8"),
        ("10.20.30.8", None),
    ],
)
def test_wp6_approved_ip_invalid_evidence(
    environment,
    identity_row,
    approved,
    observed,
):
    db = environment[0]

    with pytest.raises(
        service.ProtectedSQLServerDiscoveryError
    ) as caught:
        _wp6_observe_destination(
            environment,
            identity_row,
            approved_address=approved,
            observed_address=observed,
        )

    db.commit.assert_not_called()
    db.add.assert_not_called()

    assert "invalid-destination" not in str(caught.value)
    assert "invalid-session-address" not in str(caught.value)
    assert "synthetic-password" not in str(caught.value)


def test_wp6_approved_ip_independent_recheck(
    environment,
    identity_row,
):
    from dataclasses import replace

    db, source, registration, arguments = environment

    cursor = MagicMock()
    cursor.fetchone.return_value = identity_row

    actual = service._read_session_identity(
        cursor,
        database_name="synthetic",
        username="reader",
        address="10.20.30.8",
        port=1433,
    )

    inconsistent = replace(
        actual,
        server_ip="10.20.30.9",
    )

    with patch.object(
        service,
        "_read_session_identity",
        return_value=inconsistent,
    ):
        with pytest.raises(
            service.ProtectedSQLServerDiscoveryError
        ):
            _wp6_observe_destination(
                environment,
                identity_row,
                approved_address="10.20.30.8",
                observed_address="10.20.30.8",
            )

    db.commit.assert_not_called()
    db.add.assert_not_called()


def test_wp6_schema_visibility_valid_inventory():
    cursor = MagicMock()
    cursor.fetchmany.return_value = [
        ("archive",),
        ("dbo",),
        ("empty_schema",),
        ("reporting",),
    ]

    result = service._read_visible_schemas(cursor)

    assert result == (
        "archive",
        "dbo",
        "empty_schema",
        "reporting",
    )

    query = cursor.execute.call_args.args[0].lower()

    assert "sys.schemas" in query
    assert "order by" in query
    assert "sys.objects" not in query

    cursor.fetchmany.assert_called_once_with(
        service.MAX_OBJECTS + 1
    )


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [("",)],
        [(" ",)],
        [(" dbo",)],
        [("dbo ",)],
        [(None,)],
        [(123,)],
        [("dbo",), ("dbo",)],
        [("dbo", "unexpected")],
        [("x" * 129,)],
        [("invalid\nschema",)],
    ],
)
def test_wp6_schema_visibility_invalid_inventory(rows):
    cursor = MagicMock()
    cursor.fetchmany.return_value = rows

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_visible_schemas(cursor)


def test_wp6_schema_visibility_limit():
    cursor = MagicMock()

    cursor.fetchmany.return_value = [
        ("schema_" + str(index),)
        for index in range(service.MAX_OBJECTS + 1)
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_visible_schemas(cursor)


def test_wp6_schema_visibility_stable_inventory():
    cursor = MagicMock()

    cursor.fetchmany.side_effect = [
        [("archive",), ("dbo",), ("empty_schema",)],
        [],
        [],
        [("archive",), ("dbo",), ("empty_schema",)],
    ]

    objects, schemas = (
        service._read_metadata_with_schema_visibility(cursor)
    )

    assert objects == ()
    assert schemas == ("archive", "dbo", "empty_schema")


@pytest.mark.parametrize(
    "after",
    [
        [("dbo",)],
        [("archive",), ("dbo",), ("reporting",)],
        [("dbo",), ("replacement",)],
    ],
)
def test_wp6_schema_visibility_drift_rejected(after):
    cursor = MagicMock()

    cursor.fetchmany.side_effect = [
        [("archive",), ("dbo",)],
        [],
        [],
        after,
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_metadata_with_schema_visibility(cursor)


def test_wp6_schema_visibility_object_outside_inventory():
    cursor = MagicMock()

    cursor.fetchmany.side_effect = [
        [("dbo",)],
        [("archive", "customers", "U", 101)],
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
        [("archive", "customers", "U", 101)],
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
        [("dbo",)],
    ]

    with pytest.raises(service.ProtectedSQLServerDiscoveryError):
        service._read_metadata_with_schema_visibility(cursor)


def test_wp6_schema_visibility_protected_observation(
    environment,
    identity_row,
):
    db, source, registration, arguments = environment

    connection = MagicMock()
    cursor = connection.cursor.return_value

    cursor.fetchone.side_effect = [
        identity_row,
        identity_row,
    ]

    cursor.fetchmany.side_effect = [
        [("dbo",), ("empty_schema",)],
        [("dbo", "customers", "U", 101)],
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
        [("dbo", "customers", "U", 101)],
        [("id", 1, "int", 4, 10, 0, False, 1, 1)],
        [("dbo",), ("empty_schema",)],
    ]

    @contextmanager
    def protected_connection(**kwargs):
        yield connection, "10.20.30.8"

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
        ),
        patch.object(
            service,
            "open_protected_sqlserver_connection",
            side_effect=protected_connection,
        ),
    ):
        result = service.observe_protected_sqlserver(
            db,
            **arguments,
            capture_visible_schemas=True,
        )

    assert result.visible_schemas == ("dbo", "empty_schema")
    assert len(result.objects) == 1
    assert result.approved_ip == "10.20.30.8"
    assert result.history_eligible is False
    assert "empty_schema" not in repr(result)

    db.commit.assert_not_called()
    db.add.assert_not_called()
    cursor.close.assert_called_once()


@pytest.mark.parametrize(
    "invalid",
    [None, 0, 1, "true", "false"],
)
def test_wp6_schema_visibility_invalid_option(
    environment,
    invalid,
):
    db, source, registration, arguments = environment

    with patch.object(
        service,
        "open_protected_sqlserver_connection",
    ) as opened:
        with pytest.raises(service.ProtectedSQLServerDiscoveryError):
            service.observe_protected_sqlserver(
                db,
                **arguments,
                capture_visible_schemas=invalid,
            )

    opened.assert_not_called()
    db.execute.assert_not_called()


def test_wp6_schema_visibility_disabled_by_default(
    environment,
    identity_row,
):
    db, source, registration, arguments = environment

    connection = MagicMock()
    cursor = connection.cursor.return_value

    cursor.fetchone.side_effect = [
        identity_row,
        identity_row,
    ]

    cursor.fetchmany.side_effect = [[], []]

    @contextmanager
    def protected_connection(**kwargs):
        yield connection, "10.20.30.8"

    with (
        patch.object(
            service,
            "require_data_source_connection_manager",
        ),
        patch.object(
            service,
            "open_protected_sqlserver_connection",
            side_effect=protected_connection,
        ),
    ):
        result = service.observe_protected_sqlserver(
            db,
            **arguments,
        )

    assert result.visible_schemas is None
    assert result.history_eligible is False

    queries = [
        call.args[0].lower()
        for call in cursor.execute.call_args_list
    ]

    assert not any(
        "from sys.schemas as s" in query
        for query in queries
    )

    db.commit.assert_not_called()
