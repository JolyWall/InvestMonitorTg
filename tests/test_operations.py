import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, User
from openpyxl import load_workbook
from sqlalchemy import select, update

from invest_monitor.backup import copy_database
from invest_monitor.bot import PrivateAccess
from invest_monitor.charts import chart_bytes
from invest_monitor.config import Settings
from invest_monitor.delivery import deliver_one, enqueue, recover
from invest_monitor.exports import csv_bytes, xlsx_bytes
from invest_monitor.reports import sessions
from invest_monitor.store import Store, outbox


@pytest.mark.parametrize(
    ("chat", "user", "expected"), [("private", 7, True), ("group", 7, False), ("private", 8, False)]
)
async def test_authorization(chat: str, user: int, expected: bool) -> None:
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=1, type=chat),
        from_user=User(id=user, is_bot=False, first_name="Тест"),
    )

    async def handler(event, data):
        return True

    assert bool(await PrivateAccess({7})(handler, message, {})) == expected


async def test_delivery_deduplication_and_concurrent_claim(store: Store) -> None:
    now = datetime.now(UTC)
    await enqueue(store, "same", 7, "report", now)
    await enqueue(store, "same", 7, "other", now)
    sent = []

    async def send(user: int, text: str) -> None:
        sent.append((user, text))

    results = await asyncio.gather(deliver_one(store, send, {7}), deliver_one(store, send, {7}))
    assert sorted(results) == [False, True]
    assert sent == [(7, "report")]


async def test_floodwait_and_uncertain_recovery(store: Store) -> None:
    now = datetime.now(UTC)
    await enqueue(store, "flood", 7, "report", now)

    async def send(user: int, text: str) -> None:
        raise TelegramRetryAfter(
            method=SendMessage(chat_id=user, text=text), message="synthetic", retry_after=60
        )

    assert await deliver_one(store, send, {7})
    assert not await deliver_one(store, send, {7})
    async with store.engine.begin() as conn:
        row = (await conn.execute(select(outbox))).one()
        assert row.state == "retry"
        assert datetime.fromisoformat(row.due_at) >= now + timedelta(seconds=60)
        await conn.execute(update(outbox).values(state="processing"))
    await recover(store)
    assert not await deliver_one(store, send, {7})
    async with store.engine.connect() as conn:
        assert (await conn.execute(select(outbox.c.state))).scalar_one() == "uncertain"


def test_backup_restore(database, tmp_path) -> None:
    backup = tmp_path / "backup.db"
    restored = tmp_path / "restored.db"
    copy_database(database, backup)
    copy_database(backup, restored)
    with closing(sqlite3.connect(restored)) as conn:
        assert conn.execute("select version_num from alembic_version").fetchone() == ("0002",)
    with pytest.raises(FileExistsError):
        copy_database(database, restored)


def test_sessions_holiday_and_evening() -> None:
    settings = Settings.model_validate(
        {
            "telegram_bot_token": "fixture",
            "tinvest_token": "fixture",
            "allowed_telegram_user_ids": [7],
            "report_mode": "both",
            "report_exchange": "fixture",
        }
    )
    day = {
        "isTradingDay": True,
        "endTime": "2026-03-06T14:00:00Z",
        "closingAuctionEndTime": "2026-03-06T14:15:00Z",
        "eveningEndTime": "2026-03-06T20:00:00Z",
    }
    assert sessions(day, settings) == {
        "main": datetime(2026, 3, 6, 14, 35, tzinfo=UTC),
        "evening": datetime(2026, 3, 6, 20, 20, tzinfo=UTC),
    }
    assert not sessions({"isTradingDay": False}, settings)


def test_safe_exports() -> None:
    rows = [["=1+1", "  @A"]]
    assert csv_bytes(rows).decode("utf-8-sig").startswith("'=1+1,'  @A")
    book = load_workbook(BytesIO(xlsx_bytes({"Данные": rows})))
    assert book["Данные"]["A1"].data_type == "s"
    now = datetime.now(UTC)
    assert chart_bytes(
        [now - timedelta(days=1), now],
        [Decimal(4), Decimal(5)],
        "Капитал",
        "₽",
        series="Снимки портфеля",
    ).startswith(b"\x89PNG")


async def test_alert_is_queued_only_once(store: Store) -> None:
    from invest_monitor.notify import evaluate_alerts, get_alerts, save_alert

    class Market:
        async def read(self, service, method, data):
            assert method == "GetLastPrices"
            return {
                "lastPrices": [
                    {
                        "instrumentUid": "synthetic",
                        "price": {"units": "100", "nano": 500000000},
                        "time": "2026-03-06T14:00:00Z",
                    }
                ]
            }

    await save_alert(store, 7, "synthetic", "above", Decimal("100.50"))
    await evaluate_alerts(store, Market(), {7})
    await evaluate_alerts(store, Market(), {7})
    assert not await get_alerts(store, {7})
    async with store.engine.connect() as conn:
        item = (await conn.execute(select(outbox))).one()
        assert item.user_id == 7
        assert "Последняя сделка · 100.5" in item.text
