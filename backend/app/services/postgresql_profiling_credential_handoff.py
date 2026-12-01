"""Prepare request-scoped PostgreSQL profiling credentials.

This internal handoff delegates credential eligibility checks to the
existing authorization service and preserves the original protected
password object without extracting its plaintext value.

The caller must obtain a trusted connection snapshot and independently
established account approval before invoking this function.

Successful handoff does not authenticate the database account, prove
read-only privileges, or authorize profiling execution. The future
orchestration layer must enforce all remaining execution requirements.
"""

from uuid import UUID

from pydantic import SecretStr

from app.services.postgresql_profiling_connection_authorization import (
    PostgreSQLProfilingConnectionSnapshot,
)
from app.services.postgresql_profiling_credential_authorization import (
    PostgreSQLProfilingAccountApproval,
    validate_postgresql_profiling_credentials,
)


def prepare_postgresql_profiling_credentials(
    *,
    data_source_id: UUID,
    snapshot: PostgreSQLProfilingConnectionSnapshot,
    account_approval: PostgreSQLProfilingAccountApproval,
    username: str,
    password: SecretStr,
) -> SecretStr:
    """Validate eligibility and return the original protected password.

    The existing validator enforces the deployment execution gate,
    source and revision consistency, approved username, and nonempty
    protected password requirements on every invocation.

    Authorization failures propagate unchanged. This function does not
    extract, copy, normalize, serialize, log, cache, or persist the
    password.

    The returned password is not an authorization token. Plaintext
    extraction belongs only at the eventual authorized driver boundary.
    """

    validate_postgresql_profiling_credentials(
        data_source_id=data_source_id,
        snapshot=snapshot,
        account_approval=account_approval,
        username=username,
        password=password,
    )

    return password
