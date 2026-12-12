import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from aiogram.types import Message

from invest_monitor.bot import MENU, ChartPage, MonitorBot, show_page
from invest_monitor.config import Settings
from invest_monitor.performance import broker_performance
from invest_monitor.store import Store
from invest_monitor.views import card, position_label


def rubles(units):
    return {"currency": "rub", "units": str(units), "nano": 0}


async def test_chart_is_one_screen_and_disappears_when_leaving() -> None:
    text_message = Mock(spec=Message, photo=None)
    text_message.edit_media = AsyncMock()
    text_message.answer_photo = AsyncMock()
    chart = ChartPage("Подпись графика", [[("Карточка", "card:bond")]], b"png")

    await show_page(text_message, chart, "chart:bond", editing=True)

    media = text_message.edit_media.call_args.args[0]
    assert media.caption == "Подпись графика"
    buttons = text_message.edit_media.call_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[-1][0].callback_data == "menu"
    text_message.answer_photo.assert_not_awaited()

    photo_message = Mock(spec=Message, photo=[object()])
    photo_message.answer = AsyncMock()
    photo_message.delete = AsyncMock()
    photo_message.edit_text = AsyncMock()

    await show_page(photo_message, ("Invest Monitor", MENU), "menu", editing=True)

    photo_message.answer.assert_awaited_once()
    photo_message.delete.assert_awaited_once()
    photo_message.edit_text.assert_not_awaited()


def test_bond_has_readable_short_and_expanded_cards() -> None:
    data = {
        "uid": "bond",
        "name": "Самолёт БО-П16",
        "ticker": "RU000A10BFX7",
        "isin": "RU000A10BFX7",
        "instrumentType": "bond",
        "maturityDate": "2028-04-06T00:00:00Z",
    }
    position = {
        "instrumentType": "bond",
        "instrumentUid": "bond",
        "instrument": data,
        "quantity": {"units": "15"},
        "currentPrice": rubles(330),
        "averagePositionPrice": rubles(350),
        "currentNkd": rubles(5),
        "dailyYield": rubles(-7),
    }
    owned = [("Брокерский счёт", position)]
    quote = {"time": "2026-12-12T10:00:00Z", "price": {"units": "33", "nano": 880_000_000}}

    assert position_label(position) == "Самолёт БО-П16"
    short, short_entities = card(data, owned, quote, ZoneInfo("UTC")).render()
    assert any(entity.type == "bold" for entity in short_entities)
    assert short.startswith("Самолёт БО-П16\n")
    assert "33.88 %" in short
    assert "15 шт." in short
    assert "За день по данным брокера · -7.00 ₽" in short
    assert "06.04.2028" in short
    assert "RU000A10BFX7" not in short
    detailed, _ = card(data, owned, quote, ZoneInfo("UTC"), expanded=True).render()
    assert "ISIN · RU000A10BFX7" in detailed
    assert "НКД за шт. · 5.00 RUB" in detailed


async def test_returns_use_broker_fields_with_only_one_snapshot(store: Store) -> None:
    settings = Settings(
        telegram_bot_token="123456:example",
        tinvest_token="placeholder",
        allowed_telegram_user_ids={1},
        app_timezone="UTC",
    )
    bot = MonitorBot(store, Mock(), Mock(), settings)
    at = datetime.now(UTC)
    first, second = {"id": "test", "name": "Основной"}, {"id": "other", "name": "ИИС"}

    def snapshot(account, balance, daily, daily_percent, current):
        return {
            "account": account,
            "cash": {},
            "positions": [],
            "portfolio": {
                "totalAmountPortfolio": rubles(balance),
                "dailyYield": rubles(daily),
                "dailyYieldRelative": {"units": str(daily_percent)},
                "expectedYield": {"units": str(current)},
            },
        }

    portfolios = {"test": snapshot(first, 155, 5, 2, 8), "other": snapshot(second, 45, -1, -3, -9)}
    await store.save_sync(at, [first, second], portfolios, {}, [])
    await store.save_scope(1, {"test"})

    for route in ("portfolio", "analytics", "today"):
        page = await bot.render(route, 1, Mock(spec=Message))
        assert not isinstance(page, ChartPage)
        text, entities = page[0].render()
        assert "Капитал · 155.00 RUB" in text
        assert "За день · +5.00 ₽ (+2.00%)" in text
        assert "Текущая доходность · +8.00%" in text
        assert "API не передаёт денежный итог за всё время" in text
        assert any(entity.type == "bold" for entity in entities)

    await store.save_scope(1, {"test", "other"})
    page = await bot.render("portfolio", 1, Mock(spec=Message))
    text = page[0].render()[0]
    assert "Капитал · 200.00 RUB" in text
    assert "За день · +4.00 ₽\n" in text
    assert "Основной · +8.00%" in text and "ИИС · -9.00%" in text


def test_daily_result_distinguishes_explicit_zero_from_missing_accounts() -> None:
    missing = {"portfolio": {}}
    zero = {"portfolio": {"dailyYield": {"currency": "rub"}, "dailyYieldRelative": {}}}
    assert broker_performance({"zero": zero}).daily_text() == "+0.00 ₽ (+0.00%)"
    combined = broker_performance({"zero": zero, "missing": missing})
    assert combined.daily_amount is None
    assert combined.daily_percent is None


def page_bot(broker):
    settings = Settings(
        telegram_bot_token="123456:example",
        tinvest_token="placeholder",
        allowed_telegram_user_ids={1},
        app_timezone="UTC",
    )
    return MonitorBot(Mock(), broker, Mock(), settings)


async def test_owned_short_card_uses_snapshot_without_remote_requests() -> None:
    position = {
        "instrumentUid": "one",
        "instrumentType": "bond",
        "instrument": {"uid": "one", "instrumentType": "bond", "name": "Бонд <А & Б>"},
        "quantity": {"units": "1"},
        "currentPrice": rubles(950),
    }
    broker = Mock(read=AsyncMock())
    bot = page_bot(broker)
    portfolios = {"one": {"account": {"name": "Счёт"}, "positions": [position]}}
    text, _ = await bot.security("one", portfolios, snapshot_at="2026-12-12T10:00:00Z")

    body, entities = text.render()
    assert "Бонд <А & Б>" in body
    assert "Цена по снимку за шт. · 950.00 RUB" in body
    assert entities[0].type == "bold"
    broker.read.assert_not_awaited()


async def test_calendar_parallel_fetch_cache_and_coupon_filter() -> None:
    active = maximum = 0

    async def read(service, method, data):
        nonlocal active, maximum
        assert method == "GetBondCoupons"
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0)
        active -= 1
        tomorrow = datetime.now(UTC) + timedelta(days=1)
        return {"events": [{"couponDate": tomorrow.isoformat(), "payOneBond": rubles(20)}]}

    broker = Mock(read=AsyncMock(side_effect=read))
    bot = page_bot(broker)
    positions = [
        {"figi": f"figi{i}", "instrumentType": "bond", "instrument": {"name": f"Облигация {i}"}}
        for i in range(10)
    ] + [{"figi": "share", "instrumentType": "share"}]
    portfolios = {"one": {"account": {"name": "Счёт"}, "positions": positions}}
    page, rows = await bot.calendar(portfolios, "coupons", 0)
    assert "Будущие купоны" in page.render()[0]
    assert ("→", "calendar:coupons:1") in rows[0]
    assert broker.read.await_count == 10
    assert maximum == 4

    next_page, _ = await bot.calendar(portfolios, "coupons", 1)
    assert "Страница 2 из 2" in next_page.render()[0]
    assert broker.read.await_count == 10


async def test_slow_callback_shows_loading_then_replaces_it() -> None:
    ready = asyncio.Event()
    bot = page_bot(Mock())
    query = Mock(answer=AsyncMock())
    message = Mock(spec=Message, photo=None, message_id=1, chat=Mock(id=42))

    async def render(*args):
        await ready.wait()
        return ("Карточка готова", [])

    def edit_text(**kwargs):
        if kwargs["text"] == "Открываю карточку…":
            ready.set()

    bot.render = AsyncMock(side_effect=render)
    message.edit_text = AsyncMock(side_effect=edit_text)
    await asyncio.wait_for(bot.callback_page(query, message, "card:one"), timeout=2)

    query.answer.assert_awaited_once_with("Открываю карточку…")
    assert [call.kwargs["text"] for call in message.edit_text.await_args_list] == [
        "Открываю карточку…",
        "Карточка готова",
    ]
