from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from aiogram.types import Message

from invest_monitor.bot import MENU, ChartPage, MonitorBot, show_page
from invest_monitor.config import Settings
from invest_monitor.performance import investment_result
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
    }
    owned = [("Брокерский счёт", position)]
    quote = {"time": "2026-12-12T10:00:00Z", "price": {"units": "33", "nano": 880_000_000}}

    assert position_label(position) == "Самолёт БО-П16"
    short = card(data, owned, quote, ZoneInfo("UTC"))
    assert short.startswith("Самолёт БО-П16\n")
    assert "33.88 %" in short
    assert "15 шт." in short
    assert "06.04.2028" in short
    assert "RU000A10BFX7" not in short
    detailed = card(data, owned, quote, ZoneInfo("UTC"), expanded=True)
    assert "ISIN · RU000A10BFX7" in detailed
    assert "НКД за шт. · 5.00 RUB" in detailed


async def test_portfolio_and_analytics_exclude_deposits(store: Store) -> None:
    settings = Settings(
        telegram_bot_token="123456:example",
        tinvest_token="placeholder",
        allowed_telegram_user_ids={1},
        app_timezone="UTC",
    )
    bot = MonitorBot(store, Mock(), Mock(), settings)
    midnight = datetime.combine(datetime.now(UTC).date(), time.min, tzinfo=UTC)
    opening = midnight - timedelta(minutes=10)
    latest = midnight + timedelta(minutes=10)
    account = {"id": "test", "name": "Счёт"}
    deposit = {
        "id": "deposit",
        "date": (opening - timedelta(days=1)).isoformat(),
        "type": "OPERATION_TYPE_INPUT",
        "payment": rubles(90),
    }
    topup = {
        "id": "topup",
        "date": midnight.isoformat(),
        "type": "OPERATION_TYPE_INPUT",
        "payment": rubles(50),
    }

    def snapshot(amount):
        return {
            "test": {
                "account": account,
                "portfolio": {"totalAmountPortfolio": rubles(amount)},
                "cash": {},
                "positions": [],
            }
        }

    await store.save_sync(opening, [account], snapshot(100), {"test": [deposit]}, [])
    await store.save_sync(latest, [account], snapshot(155), {"test": [topup]}, [])
    for route in ("portfolio", "analytics", "today"):
        page = await bot.render(route, 1, Mock(spec=Message))
        assert not isinstance(page, ChartPage)
        assert "За день · +5.00 ₽" in page[0]
        assert "За всё время · +15.00 ₽" in page[0]


def test_asset_transfer_blocks_an_unreliable_result() -> None:
    result = investment_result(
        Decimal(0), Decimal(120), [("first", {"type": "OPERATION_TYPE_INPUT_SECURITIES"})]
    )
    assert result.amount is None
