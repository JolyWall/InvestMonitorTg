import logging
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from .broker import INSTRUMENTS, MARKET, Broker, BrokerError
from .config import Settings
from .delivery import enqueue, enqueue_daily
from .domain import Money, Payload, timestamp, total_by_currency
from .performance import broker_performance, daily_money, format_change
from .store import DailyReportRule, Store
from .views import (
    change_text,
    headline,
    history_points,
    local_time,
    position_items,
    position_label,
    scope_for,
    select_portfolios,
)

LOG = logging.getLogger(__name__)
DEFAULT_EXCHANGE = "MOEX"
SESSION_NAMES = {
    "main": "основная сессия",
    "evening": "вечерняя сессия",
    "fixed": "по заданному времени",
}
REPORT_MODE_LABELS = {
    "off": "Выключена",
    "main": "После основной сессии",
    "evening": "После вечерней сессии",
    "both": "После обеих сессий",
    "fixed": "В своё время",
}


def default_daily_report(settings: Settings) -> DailyReportRule:
    return DailyReportRule(settings.report_mode, settings.report_local_time)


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


def daily_overview(
    at: str,
    portfolios: Payload,
    tz: ZoneInfo,
    *,
    hide_amounts: bool,
    trading_date: date | None = None,
) -> str:
    performance = broker_performance(portfolios)
    matching_date = trading_date is None or timestamp(at).astimezone(tz).date() == trading_date
    lines = [
        f"Снимок брокера · {local_time(at, tz)}" if hide_amounts else headline(at, portfolios, tz),
        f"За день по данным брокера · {performance.daily_text(hide_amount=hide_amounts)}"
        if matching_date
        else "Снимок относится к другой дате.",
    ]
    if hide_amounts or not matching_date:
        return "\n".join(lines)

    papers: dict[str, list[Payload]] = {}
    for _, position in position_items(portfolios):
        if position.get("instrumentType") not in {"bond", "share", "etf"}:
            continue
        uid = position.get("instrumentUid") or position.get("figi")
        if uid:
            papers.setdefault(uid, []).append(position)

    rows = []
    for positions in papers.values():
        name = position_label(positions[0])[:65]
        daily = [daily_money(position) for position in positions]
        if all(value is not None for value in daily):
            currency_totals = total_by_currency(value for value in daily if value is not None)
            result = " / ".join(
                format_change(Money(amount, code))
                for code, amount in sorted(currency_totals.items())
            )
        else:
            result = "результат пока недоступен"
        prices = {
            Money.parse(position["currentPrice"])
            for position in positions
            if position.get("currentPrice")
        }
        quote = f" · {next(iter(prices)).format()} за шт." if len(prices) == 1 else ""
        rows.append((name, f"• {name} · {result}{quote}"))

    if rows:
        lines += ["", "Бумаги · результат за день и цена по снимку"]
        size = len("\n".join(lines).encode("utf-16-le")) // 2
        for index, (_, row) in enumerate(sorted(rows)):
            size += 1 + len(row.encode("utf-16-le")) // 2
            if size > 3650:
                lines.append(f"Показано {index} из {len(rows)} бумаг.")
                break
            lines.append(row)
    return "\n".join(lines)


async def close_coverage(
    broker: Broker,
    portfolios: Payload,
    trading_date: date,
    tz: ZoneInfo,
) -> tuple[int, int] | None:
    ids = sorted(
        {
            p["instrumentUid"]
            for _, p in position_items(portfolios)
            if p.get("instrumentUid") and p.get("instrumentType") in {"share", "bond"}
        }
    )
    if not ids:
        return None
    closes: set[str] = set()
    for index in range(0, len(ids), 100):
        try:
            response = await broker.read(
                MARKET,
                "GetClosePrices",
                {"instruments": [{"instrumentId": uid} for uid in ids[index : index + 100]]},
            )
        except BrokerError:
            return None
        closes.update(
            c["instrumentUid"]
            for c in response.get("closePrices", [])
            if c.get("instrumentUid")
            and c.get("time")
            and c.get("price")
            and timestamp(c["time"]).astimezone(tz).date() == trading_date
        )
    return len(closes.intersection(ids)), len(ids)


async def schedule_reports(store: Store, broker: Broker, settings: Settings) -> None:
    saved = await store.daily_reports(settings.allowed_telegram_user_ids)
    selected = {
        user: saved.get(user, default_daily_report(settings))
        for user in settings.allowed_telegram_user_ids
    }
    legacy_periods = settings.report_mode != "off"
    if not legacy_periods and all(rule.mode == "off" for rule in selected.values()):
        return

    now = datetime.now(UTC)
    tz = ZoneInfo(settings.app_timezone)
    start = now - timedelta(days=7)
    exchange = settings.report_exchange.strip() or DEFAULT_EXCHANGE
    response = await broker.read(
        INSTRUMENTS,
        "TradingSchedules",
        {
            "exchange": exchange,
            "from": start.isoformat(),
            "to": (now + timedelta(days=14)).isoformat(),
        },
    )
    matching = [
        e
        for e in response.get("exchanges", [])
        if e.get("exchange", "").casefold() == exchange.casefold()
    ]
    if len(matching) != 1:
        LOG.warning("Брокер не вернул единственный календарь для биржи %s", exchange)
        return
    days = sorted(
        (d for d in matching[0].get("days", []) if d.get("isTradingDay")), key=lambda d: d["date"]
    )
    history = [(timestamp(at), at, data) for at, data in await store.history(start.isoformat())]

    for user, rule in selected.items():
        overrides = settings.model_copy(
            update={"report_mode": rule.mode, "report_local_time": rule.local_time}
        )
        account_selection = await store.scope(user)
        if account_selection is None:
            account_selection = settings.default_account_ids or None
        changed = timestamp(rule.changed_at) if rule.changed_at else None
        for index, day in enumerate(days):
            date_at = timestamp(day["date"]).date()
            daily_slots = sessions(day, overrides)
            legacy_slots = sessions(day, settings) if legacy_periods else {}
            period_due = max(legacy_slots.values(), default=None)
            deadlines = set(daily_slots.values())
            if period_due is not None:
                deadlines.add(period_due)
            for due in sorted(deadlines):
                if not start <= due <= now:
                    continue
                daily = next(
                    (name for name, scheduled in daily_slots.items() if scheduled == due), None
                )
                if daily and changed is not None and due < changed:
                    daily = None
                if daily is None and due != period_due:
                    continue
                snapshot = next(
                    (
                        (at, data)
                        for when, at, data in history
                        if due <= when <= due + timedelta(hours=2)
                    ),
                    None,
                )
                if daily == "fixed":
                    # Report at the configured time using the newest fresh snapshot of that date.
                    window = timedelta(seconds=max(900, 2 * settings.sync_interval_seconds))
                    snapshot = next(
                        (
                            (at, data)
                            for when, at, data in reversed(history)
                            if due - window <= when <= min(now, due + timedelta(hours=2))
                            and when.astimezone(tz).date() == date_at
                        ),
                        None,
                    )
                if snapshot is None:
                    continue
                at, data = snapshot
                scope = scope_for(data, account_selection)
                if not scope:
                    continue
                scope_hash = sha256(repr(sorted(scope)).encode()).hexdigest()
                portfolios = select_portfolios(data, scope)
                if daily is not None:
                    coverage = (
                        await close_coverage(broker, portfolios, date_at, tz)
                        if daily != "fixed" and date_at == now.astimezone(tz).date()
                        else None
                    )
                    if coverage and coverage[0] < coverage[1] and now < due + timedelta(hours=2):
                        continue
                    check = (
                        f"Цены закрытия за дату получены: {coverage[0]}/{coverage[1]}."
                        if coverage is not None
                        else (
                            "Цены и результаты из снимка брокера."
                            if daily == "fixed"
                            else "Покрытие ценами закрытия неизвестно."
                        )
                    )
                    intro = f"Сводка · {date_at:%d.%m.%Y} · {SESSION_NAMES[daily]}"
                    body = daily_overview(
                        at,
                        portfolios,
                        tz,
                        hide_amounts=settings.hide_report_amounts,
                        trading_date=date_at,
                    )
                    await enqueue_daily(
                        store,
                        f"{user}:{scope_hash}:{date_at}:{daily}:daily",
                        user,
                        f"{intro}\n{body}\n{check}",
                        now,
                        rule.changed_at,
                    )
                if due != period_due:
                    continue
                next_day = (
                    timestamp(days[index + 1]["date"]).date() if index + 1 < len(days) else None
                )
                value = (
                    f"Снимок брокера · {local_time(at, tz)}"
                    if settings.hide_report_amounts
                    else headline(at, portfolios, tz)
                )
                for title, period, first in period_endings(date_at, next_day):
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
