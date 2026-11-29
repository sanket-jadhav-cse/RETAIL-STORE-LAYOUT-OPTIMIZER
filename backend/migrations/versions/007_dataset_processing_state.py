"""Persist restart-visible upload processing state."""

from alembic import op

revision = "007"
down_revision = "006"


def upgrade():
    op.execute("ALTER TABLE retail.datasets ADD COLUMN IF NOT EXISTS processing_stage VARCHAR(60)")
    op.execute("ALTER TABLE retail.datasets ADD COLUMN IF NOT EXISTS processing_rows INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE retail.datasets ADD COLUMN IF NOT EXISTS processing_error VARCHAR(500)")


def downgrade():
    raise RuntimeError("Destructive downgrade disabled; use a reviewed migration")
