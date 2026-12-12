from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from invest_monitor.config import Settings
from invest_monitor.reports import schedule_reports
from invest_monitor.store import Store, outbox


class SyntheticCalendar:
    def __init__(self, closing: datetime) -> None:
        self.closing = closing

    async def read(self, service, method, data):
        assert method == "TradingSchedules"
        return {
            "exchanges": [
                {
                    "exchange": "fixture",
                    "days": [
                        {
                            "date": self.closing.replace(
                                hour=0, minute=0, second=0, microsecond=0
                            ).isoformat(),
                            "isTradingDay": True,
                            "endTime": self.closing.isoformat(),
                        }
                    ],
                }
            ]
        }


async def test_report_recovers_saved_snapshot_and_keeps_scope_private(store: Store) -> None:
    closing = (datetime.now(UTC) - timedelta(days=2)).replace(hour=18, minute=0)
    settings = Settings.model_validate(
        {
            "telegram_bot_token": "fixture",
            "tinvest_token": "fixture",
            "allowed_telegram_user_ids": [7],
            "report_mode": "main",
            "report_exchange": "fixture",
            "hide_report_amounts": True,
            "app_timezone": "UTC",
        }
    )
    await store.save_scope(7, {"included"})
    for at, balance in ((closing - timedelta(days=1), 100), (closing + timedelta(minutes=21), 125)):
        profiles = {
            key: {
                "positions": [],
                "portfolio": {
                    "totalAmountPortfolio": {"units": str(value), "currency": "rub"},
                    "dailyYield": {"units": "17", "currency": "rub"},
                    "dailyYieldRelative": {"units": "3" if key == "included" else "9"},
                },
            }
            for key, value in (("included", balance), ("excluded", 123456))
        }
        await store.save_sync(at, [{"id": key} for key in profiles], profiles, {}, [])
    broker = SyntheticCalendar(closing)
    await schedule_reports(store, broker, settings)
    await schedule_reports(store, broker, settings)
    async with store.engine.connect() as conn:
        item = (await conn.execute(select(outbox))).one()
        assert item.user_id == 7
        assert "За день по данным брокера · +3.00%" in item.text
        assert "+9.00%" not in item.text
        assert "RUB" not in item.text and "₽" not in item.text
        assert "Покрытие ценами закрытия неизвестно." in item.text


async def test_daily_schedule_from_telegram_when_server_default_is_off(
    store: Store, monkeypatch
) -> None:
    from unittest.mock import Mock

    from aiogram.types import Message

    from invest_monitor.bot import MonitorBot
    from invest_monitor.delivery import enqueue

    real_datetime = datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            date = real_datetime(2026, 12, 4, cls.hour_for_test, tzinfo=UTC)
            return date.astimezone(tz) if tz else date.replace(tzinfo=None)

    class ReportBroker(SyntheticCalendar):
        async def read(self, service, method, data):
            if method == "GetClosePrices":
                return {
                    "closePrices": [
                        {
                            "instrumentUid": "bond",
                            "time": self.closing.isoformat(),
                            "price": {"units": "88"},
                        }
                    ]
                }
            return await super().read(service, method, data)

    Clock.hour_for_test = 16
    monkeypatch.setattr("invest_monitor.reports.datetime", Clock)
    monkeypatch.setattr("invest_monitor.store.datetime", Clock)
    settings = Settings.model_validate(
        {
            "telegram_bot_token": "fixture",
            "tinvest_token": "fixture",
            "allowed_telegram_user_ids": [7, 8],
            "report_exchange": "fixture",
            "app_timezone": "UTC",
        }
    )
    closing = real_datetime(2026, 12, 4, 17, tzinfo=UTC)
    broker = ReportBroker(closing)
    bot = MonitorBot(store, broker, Mock(), settings)
    initial, buttons = await bot.render("alerts", 7, Mock(spec=Message))
    assert "Ежедневная сводка · Выключена" in initial.render()[0]
    assert ("Ежедневная сводка", "daily") in buttons[0]
    await bot.render("daily:mode:main", 7, Mock(spec=Message))

    position = {
        "instrumentUid": "bond",
        "instrumentType": "bond",
        "instrument": {"name": "Условная облигация"},
        "dailyYield": {"units": "3", "currency": "rub"},
        "currentPrice": {"units": "880", "currency": "rub"},
    }
    profiles = {
        "account": {
            "account": {"id": "account"},
            "positions": [position],
            "portfolio": {
                "totalAmountPortfolio": {"units": "5000", "currency": "rub"},
                "dailyYield": {"units": "11", "currency": "rub"},
            },
        },
    }
    await store.save_sync(closing + timedelta(minutes=25), [{"id": "account"}], profiles, {}, [])
    Clock.hour_for_test = 18
    await schedule_reports(store, broker, settings)
    await schedule_reports(store, broker, settings)
    async with store.engine.connect() as conn:
        item = (await conn.execute(select(outbox))).one()
        assert item.user_id == 7
        assert "Условная облигация · +3.00 ₽ · 880.00 RUB за шт." in item.text
        assert "За день по данным брокера · +11.00 ₽" in item.text

    await enqueue(store, "alert:other", 7, "Ценовой порог", Clock.now(UTC))
    await bot.render("daily:mode:off", 7, Mock(spec=Message))
    await schedule_reports(store, broker, settings)
    async with store.engine.connect() as conn:
        states = {row.key: row.state for row in await conn.execute(select(outbox))}
    assert states == {item.key: "cancelled", "alert:other": "pending"}


async def test_daily_enqueue_respects_updated_preferences(store: Store) -> None:
    from invest_monitor.delivery import enqueue_daily

    await store.save_daily_report(7, "fixed", "21:35")
    rule = (await store.daily_reports({7}))[7]
    assert rule.local_time == "21:35"
    await store.save_daily_report(7, "off", "21:35")
    await enqueue_daily(
        store, "7:scope:date:fixed:daily", 7, "Устаревший отчёт", datetime.now(UTC), rule.changed_at
    )
    async with store.engine.connect() as conn:
        assert (await conn.execute(select(outbox))).first() is None


async def test_fixed_time_uses_fresh_same_day_snapshot_without_close_price_request(
    store: Store, monkeypatch
) -> None:
    real_datetime = datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            date = real_datetime(2026, 12, 4, cls.hour_for_test, tzinfo=UTC)
            return date.astimezone(tz) if tz else date.replace(tzinfo=None)

    Clock.hour_for_test = 16
    monkeypatch.setattr("invest_monitor.reports.datetime", Clock)
    monkeypatch.setattr("invest_monitor.store.datetime", Clock)
    settings = Settings.model_validate(
        {
            "telegram_bot_token": "fixture",
            "tinvest_token": "fixture",
            "allowed_telegram_user_ids": [7],
            "report_exchange": "fixture",
            "app_timezone": "UTC",
        }
    )
    await store.save_daily_report(7, "fixed", "19:00")
    snapshot_at = real_datetime(2026, 12, 4, 18, 52, tzinfo=UTC)
    await store.save_sync(
        snapshot_at,
        [{"id": "account"}],
        {
            "account": {
                "account": {"id": "account"},
                "positions": [{"instrumentUid": "bond", "instrumentType": "bond"}],
                "portfolio": {
                    "totalAmountPortfolio": {"units": "80", "currency": "rub"},
                    "dailyYield": {"units": "2", "currency": "rub"},
                },
            },
        },
        {},
        [],
    )
    Clock.hour_for_test = 19
    await schedule_reports(store, SyntheticCalendar(snapshot_at), settings)
    async with store.engine.connect() as conn:
        item = (await conn.execute(select(outbox))).one()
        assert "по заданному времени" in item.text
        assert "+2.00 ₽" in item.text
