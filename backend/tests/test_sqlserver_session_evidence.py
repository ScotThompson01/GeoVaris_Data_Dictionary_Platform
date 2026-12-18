from dataclasses import replace
from uuid import UUID

import pytest
import app.db.base
from app.services.sqlserver_session_evidence import (
    ApprovedDatabaseIdentity, DatabaseScopeVerificationError,
    RegisteredDatabaseScope, SQLServerDiscoveryObservation,
    SQLServerSessionIdentity, build_database_scope, build_sqlserver_session_evidence,
)


def inputs():
    project, source = UUID(int=1), UUID(int=2)
    digest = "a" * 64
    reg = RegisteredDatabaseScope(project, source, "sql_server", 1,
                                  "sql-test", 1433, "inventory", digest)
    approval = ApprovedDatabaseIdentity(project, source, "sql_server", 1,
                                        "reader", "server", "5", digest, "policy", 1)
    session = SQLServerSessionIdentity("inventory", "reader", "reader", "server",
                                       "5", "2001:db8::8", 1433, 51)
    obs = SQLServerDiscoveryObservation(
        data_source_id=source, connection_revision=1, trust_fingerprint=digest,
        identity=session, objects=(), approved_ip="2001:0db8::8",
    )
    return dict(registration=reg, observation=obs, approved_identity=approval)


def test_preserves_independent_addresses():
    args = inputs()
    evidence = build_sqlserver_session_evidence(**args)
    assert evidence.server_ip == "2001:db8::8"
    assert evidence.approved_ip == "2001:0db8::8"
    assert evidence.visibility_policy_id == "policy"
    scope = build_database_scope(args["registration"], evidence)
    assert scope.source_type == "sql_server"
    assert scope.scope_id.startswith("database:v1:")
    assert "2001:" not in repr(evidence)


@pytest.mark.parametrize("target,key,value", [
    ("observation", "approved_ip", "2001:db8::9"),
    ("observation", "approved_ip", None),
    ("observation", "connection_revision", True),
    ("observation", "trust_fingerprint", "b" * 64),
    ("observation", "data_source_id", UUID(int=3)),
    ("session", "server_ip", "2001:db8::9"),
    ("session", "server_port", 1434),
    ("session", "database_name", "other"),
    ("session", "original_login", "other"),
    ("session", "session_id", 0),
    ("approved_identity", "project_id", UUID(int=3)),
    ("approved_identity", "source_type", "postgresql"),
    ("approved_identity", "principal", "other"),
    ("approved_identity", "server_identity", "other"),
    ("approved_identity", "database_identity", "other"),
    ("approved_identity", "connection_revision", True),
    ("approved_identity", "visibility_policy_id", ""),
    ("approved_identity", "visibility_policy_revision", 0),
])
def test_rejects_mismatch(target, key, value):
    args = inputs()
    if target == "session":
        obs = args["observation"]
        args["observation"] = replace(obs, identity=replace(obs.identity, **{key: value}))
    else:
        args[target] = replace(args[target], **{key: value})
    with pytest.raises(DatabaseScopeVerificationError) as caught:
        build_sqlserver_session_evidence(**args)
    assert str(caught.value) == "SQL Server session scope verification failed."
