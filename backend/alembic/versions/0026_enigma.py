"""EnIGMA CTF sessions and runner EnIGMA installation flag."""

import sqlalchemy as sa
from alembic import op

revision = "0026_enigma"
down_revision = "0025_panel_accounting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runners",
        sa.Column("enigma_installed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "enigma_sessions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(length=32), nullable=False, unique=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False, server_default="misc"),
        sa.Column("challenge_name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("server_info", sa.Text(), nullable=True),
        sa.Column("flag_format", sa.String(length=100), nullable=False, server_default="flag{...}"),
        sa.Column("attachments", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("runner_id", sa.Integer(), sa.ForeignKey("runners.id", ondelete="SET NULL"), nullable=True),
        sa.Column("llm_profile_id", sa.Integer(), sa.ForeignKey("llm_profiles.id", ondelete="SET NULL"), nullable=True),
        sa.Column("llm_model", sa.String(length=200), nullable=True),
        sa.Column("max_turns", sa.Integer(), nullable=False, server_default="40"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="idle"),
        sa.Column("flag", sa.String(length=500), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("turns", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_enigma_sessions_user_id", "enigma_sessions", ["user_id"])
    op.create_table(
        "enigma_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("session_id", sa.Integer(), sa.ForeignKey("enigma_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=40), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("session_id", "seq", name="uq_enigma_events_session_seq"),
    )
    op.create_index("ix_enigma_events_session_id", "enigma_events", ["session_id"])


def downgrade() -> None:
    op.drop_index("ix_enigma_events_session_id", table_name="enigma_events")
    op.drop_table("enigma_events")
    op.drop_index("ix_enigma_sessions_user_id", table_name="enigma_sessions")
    op.drop_table("enigma_sessions")
    op.drop_column("runners", "enigma_installed")
