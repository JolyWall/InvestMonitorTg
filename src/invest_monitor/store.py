from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    URL,
    Boolean,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    event,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from .config import ReportMode
from .domain import Payload, timestamp

SCHEMA_VERSION = "0002"

metadata = MetaData()
accounts = Table(
    "accounts",
    metadata,
    Column("id", String, primary_key=True),
    Column("active", Boolean, nullable=False),
    Column("data", JSON, nullable=False),
)
snapshots = Table(
    "portfolio_snapshots",
    metadata,
    Column("captured_at", String, primary_key=True),
    Column("data", JSON, nullable=False),
)
operations = Table(
    "operations",
    metadata,
    Column("account_id", String, ForeignKey("accounts.id"), primary_key=True),
    Column("operation_id", String, primary_key=True),
    Column("occurred_at", String, nullable=False),
    Column("data", JSON, nullable=False),
)
Index("ix_operations_date", operations.c.account_id, operations.c.occurred_at)
checkpoints = Table(
    "sync_state",
    metadata,
    Column("account_id", String, ForeignKey("accounts.id"), primary_key=True),
    Column("synced_through", String, nullable=False),
)
instruments = Table(
    "instruments",
    metadata,
    Column("uid", String, primary_key=True),
    Column("seen_at", String, nullable=False),
    Column("data", JSON, nullable=False),
)
outbox = Table(
    "delivery_outbox",
    metadata,
    Column("key", String, primary_key=True),
    Column("user_id", Integer, nullable=False),
    Column("text", String, nullable=False),
    Column("state", String, nullable=False),
    Column("due_at", String, nullable=False),
    Column("attempts", Integer, nullable=False),
)
Index("ix_outbox_due", outbox.c.state, outbox.c.due_at)
preferences = Table(
    "user_settings",
    metadata,
    Column("user_id", Integer, primary_key=True),
    Column("scope", JSON, nullable=False),
)
daily_report_settings = Table(
    "daily_report_settings",
    metadata,
    Column("user_id", Integer, primary_key=True),
    Column("mode", String, nullable=False),
    Column("local_time", String, nullable=False),
    Column("changed_at", String, nullable=False),
)

alerts = Table(
    "alerts",
    metadata,
    Column("user_id", Integer, primary_key=True),
    Column("uid", String, primary_key=True),
    Column("direction", String, primary_key=True),
    Column("threshold", String, nullable=False),
    Column("triggered", Boolean, nullable=False),
    Column("last_observed_at", String, nullable=True),
)


@dataclass(frozen=True)
class DailyReportRule:
    mode: ReportMode
    local_time: str
    changed_at: str | None = None


def engine_for(path: Path) -> AsyncEngine:
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(path)))

    @event.listens_for(engine.sync_engine, "connect")
    def sqlite_pragmas(connection: Any, record: Any) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
        finally:
            cursor.close()

    return engine


async def write_rows(
    conn: AsyncConnection, table: Table, rows: list[Payload], fields: Iterable[str]
) -> None:
    if rows:
        statement = upsert(table)
        await conn.execute(
            statement.on_conflict_do_update(
                index_elements=list(table.primary_key.columns),
                set_={field: statement.excluded[field] for field in fields},
            ),
            rows,
        )


class Store:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def checkpoint_map(self) -> dict[str, str]:
        async with self.engine.connect() as conn:
            return {
                row.account_id: row.synced_through
                for row in await conn.execute(select(checkpoints))
            }

    async def instruments(self, uids: set[str] | None = None) -> dict[str, tuple[str, Payload]]:
        query = select(instruments)
        if uids is not None:
            query = query.where(instruments.c.uid.in_(uids))
        async with self.engine.connect() as conn:
            return {row.uid: (row.seen_at, row.data) for row in await conn.execute(query)}

    async def save_sync(
        self,
        at: datetime,
        account_list: list[Payload],
        portfolios: Payload,
        ledger: dict[str, list[Payload]],
        new_instruments: list[Payload],
    ) -> None:
        captured_at = at.isoformat()
        async with self.engine.begin() as conn:
            await conn.execute(update(accounts).values(active=False))
            await write_rows(
                conn,
                accounts,
                [{"id": a["id"], "active": True, "data": a} for a in account_list],
                ("active", "data"),
            )
            await write_rows(
                conn,
                instruments,
                [
                    {"uid": item["uid"], "seen_at": captured_at, "data": item}
                    for item in new_instruments
                ],
                ("seen_at", "data"),
            )
            await write_rows(
                conn,
                operations,
                [
                    {
                        "account_id": account_id,
                        "operation_id": operation["id"],
                        "occurred_at": timestamp(operation["date"]).astimezone(UTC).isoformat(),
                        "data": operation,
                    }
                    for account_id, items in ledger.items()
                    for operation in items
                ],
                ("occurred_at", "data"),
            )
            await write_rows(
                conn,
                checkpoints,
                [{"account_id": key, "synced_through": captured_at} for key in ledger],
                ("synced_through",),
            )
            await conn.execute(insert(snapshots).values(captured_at=captured_at, data=portfolios))

    async def latest(self) -> tuple[str, Payload] | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    select(snapshots).order_by(snapshots.c.captured_at.desc()).limit(1)
                )
            ).first()
            return (row.captured_at, row.data) if row else None

    async def history(self, since: str, until: str | None = None) -> list[tuple[str, Payload]]:
        query = select(snapshots).where(snapshots.c.captured_at >= since)
        if until:
            query = query.where(snapshots.c.captured_at <= until)
        async with self.engine.connect() as conn:
            return [
                (row.captured_at, row.data)
                for row in await conn.execute(query.order_by(snapshots.c.captured_at))
            ]

    async def ledger(self, ids: set[str], limit: int = 1000) -> list[tuple[str, Payload]]:
        async with self.engine.connect() as conn:
            return [
                (row.account_id, row.data)
                for row in await conn.execute(
                    select(operations)
                    .where(operations.c.account_id.in_(ids))
                    .order_by(operations.c.occurred_at.desc(), operations.c.operation_id)
                    .limit(limit)
                )
            ]

    async def scope(self, user_id: int) -> set[str] | None:
        async with self.engine.connect() as conn:
            result = (
                await conn.execute(
                    select(preferences.c.scope).where(preferences.c.user_id == user_id)
                )
            ).scalar_one_or_none()
            return set(result) if result is not None else None

    async def save_scope(self, user_id: int, scope: set[str]) -> None:
        async with self.engine.begin() as conn:
            await write_rows(
                conn, preferences, [{"user_id": user_id, "scope": sorted(scope)}], ("scope",)
            )

    async def daily_reports(self, users: set[int]) -> dict[int, DailyReportRule]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(daily_report_settings).where(daily_report_settings.c.user_id.in_(users))
            )
            return {
                row.user_id: DailyReportRule(row.mode, row.local_time, row.changed_at)
                for row in rows
            }

    async def save_daily_report(self, user: int, mode: ReportMode, local_time: str) -> None:
        statement = upsert(daily_report_settings).values(
            user_id=user, mode=mode, local_time=local_time, changed_at=datetime.now(UTC).isoformat()
        )
        async with self.engine.begin() as conn:
            result = await conn.execute(
                statement.on_conflict_do_update(
                    index_elements=["user_id"],
                    set_={
                        field: statement.excluded[field]
                        for field in ("mode", "local_time", "changed_at")
                    },
                    where=(daily_report_settings.c.mode != mode)
                    | (daily_report_settings.c.local_time != local_time),
                ).returning(daily_report_settings.c.user_id)
            )
            if result.scalar_one_or_none() is not None:
                await conn.execute(
                    update(outbox)
                    .where(
                        outbox.c.user_id == user,
                        outbox.c.state.in_(["pending", "retry"]),
                        outbox.c.key.endswith(":daily"),
                    )
                    .values(state="cancelled")
                )
