import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from sqlalchemy import literal, select, update
from sqlalchemy.dialects.sqlite import insert

from .store import Store, daily_report_settings, outbox


async def enqueue(store: Store, key: str, user_id: int, text: str, due_at: datetime) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(
            insert(outbox)
            .values(
                key=key,
                user_id=user_id,
                text=text,
                state="pending",
                due_at=due_at.isoformat(),
                attempts=0,
            )
            .on_conflict_do_nothing()
        )


async def enqueue_daily(
    store: Store, key: str, user: int, text: str, due_at: datetime, changed_at: str | None
) -> None:
    # A preference change may occur while the scheduler awaits quotes.
    saved = select(daily_report_settings.c.changed_at).where(
        daily_report_settings.c.user_id == user
    )
    valid = ~saved.exists() if changed_at is None else saved.scalar_subquery() == changed_at
    data = select(
        literal(key),
        literal(user),
        literal(text),
        literal("pending"),
        literal(due_at.isoformat()),
        literal(0),
    ).where(valid)
    statement = insert(outbox).from_select(
        ["key", "user_id", "text", "state", "due_at", "attempts"], data
    )
    async with store.engine.begin() as conn:
        await conn.execute(
            statement.on_conflict_do_update(
                index_elements=["key"],
                set_={
                    name: statement.excluded[name]
                    for name in ("text", "state", "due_at", "attempts")
                },
                where=outbox.c.state == "cancelled",
            )
        )


async def recover(store: Store) -> None:
    async with store.engine.begin() as conn:
        await conn.execute(
            update(outbox).where(outbox.c.state == "processing").values(state="uncertain")
        )


async def deliver_one(
    store: Store, send: Callable[[int, str], Awaitable[None]], users: set[int]
) -> bool:
    now = datetime.now(UTC)
    candidates = (
        select(outbox.c.key)
        .where(
            outbox.c.state.in_(["pending", "retry"]),
            outbox.c.due_at <= now.isoformat(),
        )
        .order_by(outbox.c.due_at, outbox.c.key)
        .limit(1)
    )
    async with store.engine.begin() as conn:
        row = (
            await conn.execute(
                update(outbox)
                .where(
                    outbox.c.key == candidates.scalar_subquery(),
                    outbox.c.state.in_(["pending", "retry"]),
                )
                .values(state="processing", attempts=outbox.c.attempts + 1)
                .returning(outbox)
            )
        ).first()
    if row is None:
        return False

    state = "failed"
    due = now
    if row.user_id in users:
        try:
            await send(row.user_id, row.text)
            state = "sent"
        except TelegramRetryAfter as error:
            if row.attempts < 5:
                state = "retry"
                due += timedelta(seconds=max(error.retry_after, 2**row.attempts + random.random()))
        except (TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError):
            pass
        except Exception:  # noqa: BLE001
            state = "uncertain"
    async with store.engine.begin() as conn:
        await conn.execute(
            update(outbox)
            .where(outbox.c.key == row.key)
            .values(state=state, due_at=due.isoformat())
        )
    return True


async def state_counts(store: Store) -> str:
    from sqlalchemy import func

    async with store.engine.connect() as conn:
        rows = await conn.execute(select(outbox.c.state, func.count()).group_by(outbox.c.state))
        counts = ", ".join(f"{state} {count}" for state, count in rows)
    return counts or "пусто"
