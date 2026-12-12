from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Literal

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert

from .broker import MARKET, Broker
from .domain import Payload, quotation, timestamp
from .store import Store, alerts, instruments, outbox, write_rows
from .views import compact_number, instrument_label

AlertDirection = Literal["above", "below"]


def parse_threshold(text: str) -> Decimal:
    value = text.strip().replace(",", ".")
    if len(value) > 24 or "_" in value:
        raise ValueError("Некорректное число")
    try:
        price = Decimal(value)
    except InvalidOperation:
        raise ValueError("Некорректное число") from None
    if not price.is_finite() or not (0 < price <= 1_000_000_000) or price < Decimal("0.000000001"):
        raise ValueError("Цена вне допустимого диапазона")
    return price


def price_unit(item: Payload) -> str:
    if item.get("instrumentType") == "bond":
        return "% от номинала"
    if item.get("instrumentType") in {"share", "etf", "currency"} and item.get("currency"):
        return str(item["currency"]).upper()
    return ""


def alert_key(uid: str, direction: str, threshold: Decimal, observed: str) -> str:
    return sha256(f"{uid}:{direction}:{threshold}:{observed}".encode()).hexdigest()


async def save_alert(
    store: Store,
    user: int,
    uid: str,
    direction: AlertDirection,
    threshold: Decimal,
    *,
    instrument: Payload | None = None,
) -> None:
    statement = insert(alerts).values(
        user_id=user, uid=uid, direction=direction, threshold=str(threshold), triggered=False
    )
    async with store.engine.begin() as conn:
        if instrument and instrument.get("uid") == uid:
            await write_rows(
                conn,
                instruments,
                [{"uid": uid, "seen_at": datetime.now(UTC).isoformat(), "data": instrument}],
                ("seen_at", "data"),
            )
        await conn.execute(
            statement.on_conflict_do_update(
                index_elements=["user_id", "uid", "direction"],
                set_={"threshold": str(threshold), "triggered": False, "last_observed_at": None},
            )
        )


async def remove_alert(store: Store, user: int, uid: str, direction: AlertDirection) -> None:
    async with store.engine.begin() as conn:
        row = (
            await conn.execute(
                delete(alerts)
                .where(
                    alerts.c.user_id == user, alerts.c.uid == uid, alerts.c.direction == direction
                )
                .returning(alerts.c.threshold, alerts.c.last_observed_at)
            )
        ).first()
        key_prefix = f"alert:{user}:{uid}:{direction}:"
        match = outbox.c.key.startswith(key_prefix, autoescape=True)
        if row and row.last_observed_at:
            old_key = alert_key(uid, direction, Decimal(row.threshold), row.last_observed_at)
            match = match | (outbox.c.key == f"alert:{user}:{old_key}")
        await conn.execute(
            update(outbox)
            .where(outbox.c.user_id == user, outbox.c.state.in_(["pending", "retry"]), match)
            .values(state="cancelled")
        )


async def clear_alerts(store: Store, user: int) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(delete(alerts).where(alerts.c.user_id == user))
        await conn.execute(
            update(outbox)
            .where(
                outbox.c.user_id == user,
                outbox.c.key.like("alert:%"),
                outbox.c.state.in_(["pending", "retry"]),
            )
            .values(state="cancelled")
        )


async def get_alerts(store: Store, users: set[int]) -> list:
    async with store.engine.connect() as conn:
        return list(
            await conn.execute(
                select(alerts).where(alerts.c.user_id.in_(users), alerts.c.triggered.is_(False))
            )
        )


async def evaluate_alerts(store: Store, broker: Broker, users: set[int]) -> None:
    rules = await get_alerts(store, users)
    if not rules:
        return
    uids = sorted({row.uid for row in rules})
    instruments_by_uid = await store.instruments(set(uids))
    quotes = {}
    for start in range(0, len(uids), 100):
        response = await broker.read(
            MARKET, "GetLastPrices", {"instrumentId": uids[start : start + 100]}
        )
        quotes.update(
            {
                q["instrumentUid"]: q
                for q in response.get("lastPrices", [])
                if q.get("instrumentUid") and q.get("price") and q.get("time")
            }
        )
    now = datetime.now(UTC).isoformat()
    async with store.engine.begin() as conn:
        for row in rules:
            quote = quotes.get(row.uid)
            if not quote or quote["time"] == row.last_observed_at:
                continue
            price = quotation(quote["price"])
            level = Decimal(row.threshold)
            crossed = price >= level if row.direction == "above" else price <= level
            result = await conn.execute(
                update(alerts)
                .where(
                    alerts.c.user_id == row.user_id,
                    alerts.c.uid == row.uid,
                    alerts.c.direction == row.direction,
                    alerts.c.threshold == row.threshold,
                    alerts.c.triggered.is_(False),
                )
                .values(triggered=crossed, last_observed_at=quote["time"])
                .returning(alerts.c.uid)
            )
            if crossed and result.first():
                key = alert_key(row.uid, row.direction, level, quote["time"])
                item = instruments_by_uid.get(row.uid, ("", {}))[1]
                name = instrument_label(item, row.uid)
                unit = price_unit(item)
                at = timestamp(quote["time"]).astimezone(UTC)
                condition = "от" if row.direction == "above" else "до"
                await conn.execute(
                    insert(outbox)
                    .values(
                        key=f"alert:{row.user_id}:{row.uid}:{row.direction}:{key}",
                        user_id=row.user_id,
                        due_at=now,
                        attempts=0,
                        state="pending",
                        text="\n".join(
                            [
                                f"Сработал ценовой порог · {name}",
                                f"Последняя сделка · {compact_number(price)} {unit}".rstrip(),
                                f"Условие · {condition} {compact_number(level)} {unit}".rstrip(),
                                f"Котировка · {at:%d.%m.%Y %H:%M} UTC",
                            ]
                        ),
                    )
                    .on_conflict_do_nothing()
                )
