"""Internal scope adapter. Caller supplies locked records and pinned approval."""
from app.services.database_scope_verification import (
    DatabaseScopeVerificationError, DatabaseSessionScopeEvidence,
    RegisteredDatabaseScope, build_database_scope,
)
from app.services.protected_sqlserver_discovery import (
    SQLServerDiscoveryObservation, SQLServerSessionIdentity,
)
from app.services.trusted_database_verification import ApprovedDatabaseIdentity


def build_sqlserver_session_evidence(
    *, registration: RegisteredDatabaseScope,
    observation: SQLServerDiscoveryObservation,
    approved_identity: ApprovedDatabaseIdentity,
) -> DatabaseSessionScopeEvidence:
    """Bind a protected observation to registration and approval.

    Does not authorize writes or verify inventory or approval freshness.
    """
    try:
        reg, obs, approval = registration, observation, approved_identity
        if (type(reg) is not RegisteredDatabaseScope
                or type(obs) is not SQLServerDiscoveryObservation
                or type(obs.identity) is not SQLServerSessionIdentity
                or type(approval) is not ApprovedDatabaseIdentity):
            raise ValueError
        session = obs.identity
        if not (
            reg.source_type == approval.source_type == "sql_server"
            and reg.project_id == approval.project_id
            and reg.data_source_id == obs.data_source_id == approval.data_source_id
            and type(approval.connection_revision) is int
            and reg.connection_revision == obs.connection_revision
            == approval.connection_revision
            and reg.trust_fingerprint == obs.trust_fingerprint
            == approval.trust_fingerprint
            and session.principal == session.original_login == approval.principal
            and session.server_identity == approval.server_identity
            and session.database_identity == approval.database_identity
            and type(session.session_id) is int and session.session_id > 0
            and obs.history_eligible is False
        ):
            raise ValueError

        evidence = DatabaseSessionScopeEvidence(
            source_type=reg.source_type, host=reg.host,
            port=session.server_port, database_name=session.database_name,
            principal=session.principal, server_identity=session.server_identity,
            database_identity=session.database_identity,
            server_ip=session.server_ip, approved_ip=obs.approved_ip,
            trust_fingerprint=obs.trust_fingerprint,
            visibility_policy_id=approval.visibility_policy_id,
            visibility_policy_revision=approval.visibility_policy_revision,
            connection_revision=obs.connection_revision,
            data_source_id=obs.data_source_id,
        )
        build_database_scope(reg, evidence)
        return evidence
    except Exception:
        raise DatabaseScopeVerificationError(
            "SQL Server session scope verification failed."
        ) from None
