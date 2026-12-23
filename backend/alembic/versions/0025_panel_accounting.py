"""Snapshot inherited tokens and identify an unclaimed chat turn."""

import sqlalchemy as sa
from alembic import op

revision = "0025_panel_accounting"
down_revision = "0024_vast_llm"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_sessions", sa.Column("pending_turn_seq", sa.Integer(), nullable=True))
    op.add_column("scans", sa.Column("tokens_base", sa.BigInteger(), nullable=True))
    # A parent continued in place after the fork no longer holds the original counter.
    # Leave unknown baselines NULL rather than subtracting unrelated usage.
    op.execute("""
        UPDATE scans AS child SET tokens_base = parent.total_tokens
        FROM scans AS parent
        WHERE child.parent_scan_id = parent.id
          AND parent.finished_at <= child.created_at
          AND parent.total_tokens IS NOT NULL
    """)


def downgrade() -> None:
    op.drop_column("scans", "tokens_base")
    op.drop_column("agent_sessions", "pending_turn_seq")
