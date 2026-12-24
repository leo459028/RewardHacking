"""API key expiry and issuer (v1.6.6 D9)

Two nullable columns and one index on ``tenant_api_keys``. Existing rows are not changed: both columns stay NULL, so a
key issued before v1.6.6 has no expiry and no recorded issuer. A downgrade drops both columns: every key stops
expiring, and a cascade revocation has nothing left to follow.

Revision ID: 202612230001
Revises: 202612050001
Create Date: 2026-12-23 23:12:00
"""
from alembic import op
import sqlalchemy as sa

revision = "202612230001"
down_revision = "202612050001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_api_keys", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("tenant_api_keys", sa.Column("issued_by_key_id", sa.String(length=128), nullable=True))
    op.create_index("ix_tenant_api_keys_issued_by_key_id", "tenant_api_keys", ["issued_by_key_id"])


def downgrade() -> None:
    op.drop_index("ix_tenant_api_keys_issued_by_key_id", table_name="tenant_api_keys")
    op.drop_column("tenant_api_keys", "issued_by_key_id")
    op.drop_column("tenant_api_keys", "expires_at")
