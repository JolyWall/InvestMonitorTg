import asyncio
import logging
from collections.abc import Awaitable, Callable

from .bot import MonitorBot
from .config import Settings
from .delivery import deliver_one
from .notify import evaluate_alerts
from .reports import schedule_reports

LOG = logging.getLogger(__name__)
SendMessage = Callable[[int, str], Awaitable[None]]


async def repeat(name: str, interval: int, job: Callable[[], Awaitable[None]]) -> None:
    while True:
        try:
            await job()
        except Exception as error:  # noqa: BLE001
            LOG.warning("Задача %s прервана (%s)", name, type(error).__name__)
        await asyncio.sleep(interval)


def start_workers(
    monitor: MonitorBot,
    settings: Settings,
    send: SendMessage,
    sync_slots: asyncio.Semaphore,
) -> list[asyncio.Task[None]]:
    async def refresh() -> None:
        async with sync_slots:
            await monitor.sync.refresh()

    async def reports() -> None:
        async with asyncio.timeout(90):
            await schedule_reports(monitor.store, monitor.broker, settings)

    async def alerts() -> None:
        async with asyncio.timeout(90):
            await evaluate_alerts(monitor.store, monitor.broker, settings.allowed_telegram_user_ids)

    async def drain() -> None:
        for _ in range(10):
            if not await deliver_one(monitor.store, send, settings.allowed_telegram_user_ids):
                break

    return [
        asyncio.create_task(repeat("синхронизация", settings.sync_interval_seconds, refresh)),
        asyncio.create_task(repeat("отчёты", 300, reports)),
        asyncio.create_task(repeat("уведомления", 60, alerts)),
        asyncio.create_task(repeat("доставка", 5, drain)),
    ]


async def stop_workers(workers: list[asyncio.Task[None]]) -> None:
    for worker in workers:
        worker.cancel()
    await asyncio.gather(*workers, return_exceptions=True)
