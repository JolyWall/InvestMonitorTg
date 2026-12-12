from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from .broker import INSTRUMENTS, MARKET, Broker
from .config import Settings
from .delivery import enqueue
from .domain import Payload, timestamp
from .performance import broker_performance
from .store import Store
from .views import change_text, headline, history_points, local_time, scope_for, select_portfolios


def sessions(day: Payload, settings: Settings) -> dict[str, datetime]:
    if not day.get("isTradingDay"):
        return {}
    mode = settings.report_mode
    if mode == "fixed":
        trading_date = timestamp(day["date"]).date()
        at = datetime.combine(
            trading_date,
            time.fromisoformat(settings.report_local_time),
            tzinfo=ZoneInfo(settings.app_timezone),
        )
        return {"fixed": at.astimezone(UTC)}
    result = {}
    main_times = [
        timestamp(day[key])
        for key in ("endTime", "closingAuctionEndTime")
        if day.get(key) and timestamp(day[key]).year > 1970
    ]
    delay = timedelta(minutes=settings.report_delay_minutes)
    if mode in {"main", "both"} and main_times:
        result["main"] = max(main_times).astimezone(UTC) + delay
    if mode in {"evening", "both"} and day.get("eveningEndTime"):
        evening = timestamp(day["eveningEndTime"])
        if evening.year > 1970 and (not main_times or evening > max(main_times)):
            result["evening"] = evening.astimezone(UTC) + delay
    return result


def period_endings(day: date, following: date | None) -> list[tuple[str, str, date]]:
    if following is None:
        return []
    result = []
    iso = day.isocalendar()
    next_iso = following.isocalendar()
    if (iso.year, iso.week) != (next_iso.year, next_iso.week):
        result.append(
            ("Неделя", f"{iso.year}-W{iso.week:02d}", day - timedelta(days=day.weekday()))
        )
    if (day.year, day.month) != (following.year, following.month):
        result.append(("Месяц", f"{day:%Y-%m}", day.replace(day=1)))
    if day.year != following.year:
        result.append(("Год", f"{day:%Y}", day.replace(month=1, day=1)))
    return result


async def schedule_reports(store: Store, broker: Broker, settings: Settings) -> None:
    if settings.report_mode == "off":
        return
    now = datetime.now(UTC)
    tz = ZoneInfo(settings.app_timezone)
    start = now - timedelta(days=7)
    response = await broker.read(
        INSTRUMENTS,
        "TradingSchedules",
        {
            "exchange": settings.report_exchange,
            "from": start.isoformat(),
            "to": (now + timedelta(days=14)).isoformat(),
        },
    )
    matching = [
        e
        for e in response.get("exchanges", [])
        if e.get("exchange", "").casefold() == settings.report_exchange.casefold()
    ]
    if len(matching) != 1:
        return
    days = sorted(
        (d for d in matching[0].get("days", []) if d.get("isTradingDay")), key=lambda d: d["date"]
    )
    history = await store.history(start.isoformat())
    for i, day in enumerate(days):
        date_at = timestamp(day["date"]).date()
        slots = sessions(day, settings)
        for session, due in slots.items():
            if not start <= due <= now:
                continue
            candidates = [
                (at, data)
                for at, data in history
                if due <= timestamp(at) <= due + timedelta(hours=2)
            ]
            if not candidates:
                continue
            at, data = candidates[0]
            ids = sorted(
                {
                    p["instrumentUid"]
                    for item in data.values()
                    for p in item["positions"]
                    if p.get("instrumentUid") and p.get("instrumentType") in {"share", "bond"}
                }
            )
            # GetClosePrices returns a latest close, not a session-specific historical valuation.
            close_count: int | None = None
            if ids and date_at == now.astimezone(tz).date():
                closes: set[str] = set()
                for index in range(0, len(ids), 100):
                    response = await broker.read(
                        MARKET,
                        "GetClosePrices",
                        {
                            "instruments": [
                                {"instrumentId": uid} for uid in ids[index : index + 100]
                            ],
                        },
                    )
                    closes.update(
                        c["instrumentUid"]
                        for c in response.get("closePrices", [])
                        if c.get("instrumentUid")
                        and c.get("time")
                        and c.get("price")
                        and timestamp(c["time"]).astimezone(tz).date() == date_at
                    )
                close_count = len(closes)
                if close_count < len(ids) and now < due + timedelta(hours=2):
                    continue
            for user in settings.allowed_telegram_user_ids:
                selected = await store.scope(user)
                if selected is None:
                    selected = settings.default_account_ids or None
                scope = scope_for(data, selected)
                if not scope:
                    continue
                scope_hash = sha256(repr(sorted(scope)).encode()).hexdigest()
                intro = (
                    f"Сводка · {date_at:%d.%m.%Y} · "
                    + {
                        "main": "основная сессия",
                        "evening": "вечерняя сессия",
                        "fixed": "по времени",
                    }[session]
                )
                portfolios = select_portfolios(data, scope)
                value = (
                    f"Снимок брокера · {local_time(at, tz)}"
                    if settings.hide_report_amounts
                    else headline(at, portfolios, tz)
                )
                coverage = (
                    f"Цены закрытия за дату получены: {close_count}/{len(ids)}."
                    if close_count is not None
                    else "Покрытие ценами закрытия неизвестно."
                )
                performance = broker_performance(portfolios)
                daily_change = (
                    f"За день по данным брокера · {performance.daily_text(hide_amount=settings.hide_report_amounts)}"
                    if timestamp(at).astimezone(tz).date() == date_at
                    else "Снимок относится к другой дате."
                )
                text = f"{intro}\n{value}\n{daily_change}\n{coverage}"
                await enqueue(
                    store, f"{user}:{scope_hash}:{date_at}:{session}:daily", user, text, now
                )
                if due != max(slots.values()):
                    continue
                following = timestamp(days[i + 1]["date"]).date() if i + 1 < len(days) else None
                for title, period, first in period_endings(date_at, following):
                    beginning = datetime.combine(first, time(), tz).astimezone(UTC)
                    data_rows = await store.history(beginning.isoformat(), at)
                    points = history_points(data_rows, scope)
                    detail = change_text(points, hide_amount=settings.hide_report_amounts)
                    await enqueue(
                        store,
                        f"{user}:{scope_hash}:{period}:period",
                        user,
                        f"{title} · {period}\n{value}\n{detail}",
                        now,
                    )
