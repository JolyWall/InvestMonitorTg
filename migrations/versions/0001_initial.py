"""Базовые таблицы Invest Monitor."""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("active", sa.Boolean, nullable=False),
        sa.Column("data", sa.JSON, nullable=False),
    )
    op.create_table(
        "portfolio_snapshots",
        sa.Column("captured_at", sa.String, primary_key=True),
        sa.Column("data", sa.JSON, nullable=False),
    )
    op.create_table(
        "operations",
        sa.Column("account_id", sa.String, sa.ForeignKey("accounts.id"), primary_key=True),
        sa.Column("operation_id", sa.String, primary_key=True),
        sa.Column("occurred_at", sa.String, nullable=False),
        sa.Column("data", sa.JSON, nullable=False),
    )
    op.create_index("ix_operations_date", "operations", ["account_id", "occurred_at"])
    op.create_table(
        "sync_state",
        sa.Column("account_id", sa.String, sa.ForeignKey("accounts.id"), primary_key=True),
        sa.Column("synced_through", sa.String, nullable=False),
    )
    op.create_table(
        "instruments",
        sa.Column("uid", sa.String, primary_key=True),
        sa.Column("seen_at", sa.String, nullable=False),
        sa.Column("data", sa.JSON, nullable=False),
    )
    op.create_table(
        "delivery_outbox",
        sa.Column("key", sa.String, primary_key=True),
        sa.Column("user_id", sa.Integer, nullable=False),
        sa.Column("text", sa.String, nullable=False),
        sa.Column("state", sa.String, nullable=False),
        sa.Column("due_at", sa.String, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
    )
    op.create_index("ix_outbox_due", "delivery_outbox", ["state", "due_at"])
    op.create_table(
        "user_settings",
        sa.Column("user_id", sa.Integer, primary_key=True),
        sa.Column("scope", sa.JSON, nullable=False),
    )
    op.create_table(
        "alerts",
        sa.Column("user_id", sa.Integer, primary_key=True),
        sa.Column("uid", sa.String, primary_key=True),
        sa.Column("direction", sa.String, primary_key=True),
        sa.Column("threshold", sa.String, nullable=False),
        sa.Column("triggered", sa.Boolean, nullable=False),
        sa.Column("last_observed_at", sa.String, nullable=True),
    )


def downgrade() -> None:
    raise RuntimeError(
        "Откат этой миграции удаляет данные. Используйте проверенную резервную копию."
    )
