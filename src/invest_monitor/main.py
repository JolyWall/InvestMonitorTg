import asyncio
import fcntl
import logging
import os
from collections.abc import Awaitable, Callable

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from pydantic import ValidationError
from sqlalchemy import text

from .bot import MonitorBot
from .broker import TInvest, broker_session
from .config import Settings
from .delivery import deliver_one, recover
from .notify import evaluate_alerts
from .reports import schedule_reports
from .store import Store, engine_for
from .sync import Synchronizer

LOG = logging.getLogger(__name__)


class EnvironmentSession(AiohttpSession):
    """Use the host's HTTPS proxy and system CA bundle for Telegram."""

    async def create_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=True)
        return self._session


async def repeat(name: str, interval: int, job: Callable[[], Awaitable[None]]) -> None:
    while True:
        try:
            await job()
        except Exception as error:  # noqa: BLE001
            LOG.warning("Задача %s прервана (%s)", name, type(error).__name__)
        await asyncio.sleep(interval)


async def run(settings: Settings) -> None:
    settings.database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = settings.database_path.resolve().with_suffix(".pidlock")
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        await run_locked(settings)


async def run_locked(settings: Settings) -> None:
    engine = engine_for(settings.database_path)
    try:
        async with engine.connect() as conn:
            version = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one()
            if version != "0001":
                raise RuntimeError("Требуется применение миграций")
        store = Store(engine)
        await recover(store)
        bot = Bot(settings.telegram_bot_token.get_secret_value(), session=EnvironmentSession())
        async with bot.context(), broker_session(settings.tinvest_ca_file) as session:
            await bot.get_me(request_timeout=15)
            LOG.info("Telegram подключён. Отправьте боту /start в личном чате.")
            broker = TInvest(session, settings.tinvest_token.get_secret_value())
            sync = Synchronizer(broker, store, settings.operation_overlap_days)
            dp = Dispatcher()
            dp.include_router(MonitorBot(store, broker, sync, settings).router())

            async def monitor_reports() -> None:
                async with asyncio.timeout(90):
                    await schedule_reports(store, broker, settings)

            async def monitor_alerts() -> None:
                async with asyncio.timeout(90):
                    await evaluate_alerts(store, broker, settings.allowed_telegram_user_ids)

            async def send(user: int, message: str) -> None:
                await bot.send_message(user, message, request_timeout=20)

            async def drain() -> None:
                for _ in range(10):
                    if not await deliver_one(store, send, settings.allowed_telegram_user_ids):
                        break

            workers = [
                asyncio.create_task(
                    repeat("синхронизация", settings.sync_interval_seconds, sync.refresh)
                ),
                asyncio.create_task(repeat("отчёты", 300, monitor_reports)),
                asyncio.create_task(repeat("уведомления", 60, monitor_alerts)),
                asyncio.create_task(repeat("доставка", 5, drain)),
            ]
            try:
                await dp.start_polling(
                    bot,
                    allowed_updates=["message", "callback_query"],
                    close_bot_session=False,
                    tasks_concurrency_limit=10,
                )
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
    finally:
        await engine.dispose()


def main() -> None:
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # Ошибки транспорта и URL внешних библиотек могут включать адреса с токенами.
    logging.getLogger("aiogram").setLevel(logging.CRITICAL + 1)
    try:
        asyncio.run(run(Settings()))  # type: ignore[call-arg]
    except ValidationError:
        raise SystemExit("Проверьте токены, список допуска и настройки окружения.") from None
    except BlockingIOError:
        raise SystemExit("Другой экземпляр уже использует эту базу.") from None
    except KeyboardInterrupt:
        pass
    except Exception as error:  # noqa: BLE001
        raise SystemExit(
            f"Запуск прерван ({type(error).__name__}). Проверьте конфигурацию и миграции."
        ) from None


if __name__ == "__main__":
    main()
