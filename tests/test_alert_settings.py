from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

from aiogram.types import ForceReply, Message
from sqlalchemy import select

from invest_monitor.bot import ChartPage, MonitorBot
from invest_monitor.config import Settings
from invest_monitor.delivery import enqueue
from invest_monitor.notify import evaluate_alerts, get_alerts, save_alert
from invest_monitor.store import Store, outbox

BOND = {"uid": "bond-test", "name": "Условная облигация", "instrumentType": "bond"}


async def test_alert_settings_select_paper_enter_comma_price_and_remove(store: Store) -> None:
    settings = Settings(
        telegram_bot_token="123456:example",
        tinvest_token="placeholder",
        allowed_telegram_user_ids={7},
    )
    broker = Mock(read=AsyncMock())
    bot = MonitorBot(store, broker, Mock(), settings)
    at = datetime.now(UTC)
    account = {"id": "test", "name": "Счёт"}
    position = {
        "instrumentUid": BOND["uid"],
        "instrumentType": "bond",
        "instrument": BOND,
    }
    await store.save_sync(
        at, [account], {"test": {"account": account, "positions": [position]}}, {}, [BOND]
    )
    message = Mock(spec=Message, answer=AsyncMock(return_value=Mock(message_id=91)))
    _, settings_buttons = await bot.render("alerts", 7, message)
    assert ("Ценовые пороги", "levels") in settings_buttons[1]
    _, papers = await bot.render("level:pick:0", 7, message)
    assert ("Условная облигация", "level:paper:bond-test") in papers[0]
    _, options = await bot.render("level:paper:bond-test", 7, message)
    assert ("Цена до… ↓", "level:set:b:bond-test") in options[0]

    await bot.prompt_alert(message, 7, "bond-test", "below")
    assert isinstance(message.answer.call_args.kwargs["reply_markup"], ForceReply)
    assert "% от номинала" in message.answer.call_args.kwargs["text"]
    answer = Mock(
        spec=Message, text="85,50", reply_to_message=Mock(message_id=91), answer=AsyncMock()
    )
    assert await bot.accept_alert_input(answer, 8) is False
    assert await bot.accept_alert_input(answer, 7)
    assert (await get_alerts(store, {7}))[0].threshold == "85.50"
    page = await bot.render("levels", 7, message)
    assert not isinstance(page, ChartPage)
    assert "Условная облигация · до 85.5 % от номинала" in page[0].render()[0]
    assert ("Убрать · до 85.5 · Условная облигация", "level:drop:b:bond-test") in page[1][0]
    await bot.render("level:drop:b:bond-test", 7, message)
    assert await get_alerts(store, {7}) == []
    broker.read.assert_not_awaited()


async def test_removing_alert_cancels_only_its_queued_message(store: Store) -> None:
    from invest_monitor.notify import remove_alert

    quote = {
        "instrumentUid": BOND["uid"],
        "price": {"units": "80"},
        "time": "2026-12-12T10:00:00Z",
    }
    broker = Mock(read=AsyncMock(return_value={"lastPrices": [quote]}))
    await save_alert(store, 7, BOND["uid"], "below", Decimal(90), instrument=BOND)
    await save_alert(store, 8, BOND["uid"], "below", Decimal(90), instrument=BOND)
    await evaluate_alerts(store, broker, {7, 8})
    await enqueue(store, "7:scope:date:main:daily", 7, "Ежедневная сводка", datetime.now(UTC))
    await remove_alert(store, 7, BOND["uid"], "below")
    async with store.engine.connect() as conn:
        rows = (await conn.execute(select(outbox))).all()
    assert len(rows) == 3
    assert any(
        r.user_id == 7 and "Условная облигация" in r.text and r.state == "cancelled" for r in rows
    )
    assert any(r.user_id == 8 and r.state == "pending" for r in rows)
    assert any(r.key.endswith(":daily") and r.state == "pending" for r in rows)
