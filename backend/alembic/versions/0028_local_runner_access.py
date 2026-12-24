"""Per-user permission to create and use a local runner."""

import sqlalchemy as sa
from alembic import op

revision = "0028_local_runner_access"
down_revision = "0027_runner_ownership"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keeps the existing behaviour: local runners were allowed for every account until an admin forbids one.
    op.add_column(
        "users",
        sa.Column("local_runner_access", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.drop_column("users", "local_runner_access")
