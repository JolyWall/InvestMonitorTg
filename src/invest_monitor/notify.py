from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert

from .domain import quotation
from .store import Store, alerts, outbox


async def save_alert(store: Store, user: int, uid: str, direction: str, threshold: Decimal) -> None:
    statement = insert(alerts).values(
        user_id=user, uid=uid, direction=direction, threshold=str(threshold), triggered=False
    )
    async with store.engine.begin() as conn:
        await conn.execute(
            statement.on_conflict_do_update(
                index_elements=["user_id", "uid", "direction"],
                set_={"threshold": str(threshold), "triggered": False, "last_observed_at": None},
            )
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
            .values(state="failed")
        )


async def get_alerts(store: Store, users: set[int]) -> list:
    async with store.engine.connect() as conn:
        return list(
            await conn.execute(
                select(alerts).where(alerts.c.user_id.in_(users), alerts.c.triggered.is_(False))
            )
        )


async def evaluate_alerts(store: Store, broker, users: set[int]) -> None:
    from .broker import MARKET

    rules = await get_alerts(store, users)
    uids = sorted({row.uid for row in rules})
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
                key = sha256(
                    f"{row.uid}:{row.direction}:{level}:{quote['time']}".encode()
                ).hexdigest()
                await conn.execute(
                    insert(outbox)
                    .values(
                        key=f"alert:{row.user_id}:{key}",
                        user_id=row.user_id,
                        due_at=now,
                        attempts=0,
                        state="pending",
                        text=(
                            f"Достигнут ценовой уровень\n{row.uid}\n"
                            f"Последняя сделка: {price:f} · порог: {level:f}\n{quote['time']} UTC"
                        ),
                    )
                    .on_conflict_do_nothing()
                )
