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
