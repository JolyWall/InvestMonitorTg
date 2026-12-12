from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from invest_monitor.store import Store, engine_for


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "invest.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    command.upgrade(Config("alembic.ini"), "head")
    command.upgrade(Config("alembic.ini"), "head")
    return path


@pytest.fixture
async def store(database: Path) -> AsyncIterator[Store]:
    engine = engine_for(database)
    try:
        yield Store(engine)
    finally:
        await engine.dispose()
