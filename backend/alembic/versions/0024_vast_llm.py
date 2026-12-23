"""Vast.ai accounts and GGUF deployments."""

import sqlalchemy as sa
from alembic import op

revision = "0024_vast_llm"
down_revision = "0023_persona_skills"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("llm_profiles", sa.Column("codex_only", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "vast_accounts",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key_enc", sa.Text(), nullable=False),
    )
    op.create_table(
        "vast_deployments",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("offer_id", sa.Integer(), nullable=False),
        sa.Column("instance_id", sa.Integer()),
        sa.Column("profile_id", sa.Integer(), sa.ForeignKey("llm_profiles.id", ondelete="SET NULL")),
        sa.Column("label", sa.String(100), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("hourly", sa.Float(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("remote_key_enc", sa.Text(), nullable=False),
        sa.Column("relay_key_enc", sa.Text(), nullable=False),
        sa.Column("vast_key_enc", sa.Text(), nullable=False),
        sa.Column("certificate", sa.Text(), nullable=False),
        sa.Column("endpoint", sa.String(500)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_vast_deployments_user_id", "vast_deployments", ["user_id"])


def downgrade() -> None:
    op.drop_table("vast_deployments")
    op.drop_table("vast_accounts")
    op.drop_column("llm_profiles", "codex_only")
