import asyncio
import os
from pathlib import Path

from alembic import context
from dotenv import dotenv_values
from sqlalchemy.engine import Connection

from invest_monitor.store import engine_for, metadata


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


async def run() -> None:
    path = Path(
        os.environ.get("DATABASE_PATH")
        or dotenv_values().get("DATABASE_PATH")
        or "data/invest_monitor.db"
    )
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    engine = engine_for(path)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Используйте миграцию с подключением к SQLite")
connection = context.config.attributes.get("connection")
if connection is not None:
    migrate(connection)
else:
    asyncio.run(run())
