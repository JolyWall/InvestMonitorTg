"""Расписание ежедневных уведомлений по пользователям."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "daily_report_settings",
        sa.Column("user_id", sa.Integer, primary_key=True),
        sa.Column("mode", sa.String, nullable=False),
        sa.Column("local_time", sa.String, nullable=False),
        sa.Column("changed_at", sa.String, nullable=False),
    )


def downgrade() -> None:
    raise RuntimeError(
        "Откат удаляет настройки ежедневных уведомлений. Используйте резервную копию."
    )
