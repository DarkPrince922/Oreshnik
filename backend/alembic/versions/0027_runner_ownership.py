"""Personal runners: owner, per-owner names, and remote «Код» state."""

import sqlalchemy as sa
from alembic import op

revision = "0027_runner_ownership"
down_revision = "0026_enigma"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runners", sa.Column("owner_id", sa.Integer(), nullable=True))
    op.execute(
        """
        UPDATE runners SET owner_id = (
            SELECT id FROM users
            WHERE role = 'admin'
            ORDER BY id LIMIT 1
        )
        WHERE owner_id IS NULL
        """
    )
    op.execute(
        """
        UPDATE runners SET owner_id = (SELECT id FROM users ORDER BY id LIMIT 1)
        WHERE owner_id IS NULL
        """
    )
    op.alter_column("runners", "owner_id", nullable=False)
    op.create_foreign_key(
        "fk_runners_owner_id_users", "runners", "users", ["owner_id"], ["id"], ondelete="CASCADE"
    )
    op.create_index("ix_runners_owner_id", "runners", ["owner_id"])
    op.execute("ALTER TABLE runners DROP CONSTRAINT IF EXISTS runners_name_key")
    op.create_unique_constraint("uq_runners_owner_name", "runners", ["owner_id", "name"])
    op.add_column(
        "runners", sa.Column("agent_installed", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column("runners", sa.Column("agent_token_enc", sa.Text(), nullable=True))
    op.add_column(
        "agent_sessions",
        sa.Column("runner_id", sa.Integer(), sa.ForeignKey("runners.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_agent_sessions_runner_id", "agent_sessions", ["runner_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_sessions_runner_id", table_name="agent_sessions")
    op.drop_column("agent_sessions", "runner_id")
    op.drop_column("runners", "agent_token_enc")
    op.drop_column("runners", "agent_installed")
    op.drop_constraint("uq_runners_owner_name", "runners", type_="unique")
    op.create_unique_constraint("runners_name_key", "runners", ["name"])
    op.drop_index("ix_runners_owner_id", table_name="runners")
    op.drop_constraint("fk_runners_owner_id_users", "runners", type_="foreignkey")
    op.drop_column("runners", "owner_id")
