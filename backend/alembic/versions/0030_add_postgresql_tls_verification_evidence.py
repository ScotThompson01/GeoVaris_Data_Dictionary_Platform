"""Add trusted PostgreSQL TLS verification and authorization evidence.

Revision ID: 0030
Revises: 0029

Existing records retain their original values. Missing fingerprints
must not be interpreted as trusted TLS evidence.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0030"
down_revision: Union[str, None] = "0029"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable, non-secret TLS fingerprint evidence."""

    op.add_column(
        "postgresql_connection_identities",
        sa.Column(
            "verified_ca_sha256",
            sa.String(length=64),
            nullable=True,
        ),
    )

    op.add_column(
        "data_quality_execution_connection_authorizations",
        sa.Column(
            "authorized_ca_sha256",
            sa.String(length=64),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Remove TLS fingerprint evidence.

    WARNING: Downgrading destroys recorded TLS fingerprints.
    Preserve required governance evidence before any approved
    production downgrade.
    """

    op.drop_column(
        "data_quality_execution_connection_authorizations",
        "authorized_ca_sha256",
    )

    op.drop_column(
        "postgresql_connection_identities",
        "verified_ca_sha256",
    )
