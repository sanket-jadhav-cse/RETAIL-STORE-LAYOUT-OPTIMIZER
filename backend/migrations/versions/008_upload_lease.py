"""Fence stale upload workers after scheduler/instance interruption."""

from alembic import op

revision = "008"
down_revision = "007"


def upgrade():
    op.execute("ALTER TABLE retail.datasets ADD COLUMN IF NOT EXISTS processing_claim_token UUID")
    op.execute("ALTER TABLE retail.datasets ADD COLUMN IF NOT EXISTS processing_lease_until TIMESTAMPTZ")
    op.execute("ALTER TABLE retail.datasets ADD COLUMN IF NOT EXISTS processing_attempts INTEGER NOT NULL DEFAULT 0")
    op.execute("CREATE INDEX IF NOT EXISTS ix_datasets_processing_claim ON retail.datasets (processing_status, processing_lease_until, imported_at) WHERE processing_status = 'Processing'")


def downgrade():
    raise RuntimeError("Destructive downgrade disabled; use a reviewed migration")
