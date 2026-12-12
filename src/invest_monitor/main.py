import asyncio
import fcntl
import logging
import os

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp import web
from pydantic import ValidationError
from sqlalchemy import text

from .bot import MonitorBot
from .broker import TInvest, broker_session
from .config import Settings
from .delivery import recover
from .invitations import InvitationRegistry
from .onboarding_bot import identity_router, invitation_router
from .onboarding_web import onboarding_app
from .runtime import repeat, start_workers, stop_workers
from .store import SCHEMA_VERSION, Store, engine_for
from .sync import Synchronizer
from .tenants import TenantManager, open_tenant

LOG = logging.getLogger(__name__)


class EnvironmentSession(AiohttpSession):
    """Use the host's HTTPS proxy and system CA bundle for Telegram."""

    async def create_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=True)
        return self._session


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
            if version != SCHEMA_VERSION:
                raise RuntimeError("Требуется применение миграций")
        store = Store(engine)
        await recover(store)
        bot = Bot(settings.telegram_bot_token.get_secret_value(), session=EnvironmentSession())
        async with bot.context(), broker_session(settings.tinvest_ca_file) as session:
            await bot.get_me(request_timeout=15)
            LOG.info("Telegram подключён. Отправьте боту /start в личном чате.")
            broker = TInvest(session, settings.tinvest_token.get_secret_value())
            sync = Synchronizer(broker, store, settings.operation_overlap_days)
            owner = MonitorBot(store, broker, sync, settings)
            await serve(bot, owner, settings)
    finally:
        await engine.dispose()


async def serve(bot: Bot, owner: MonitorBot, settings: Settings) -> None:
    dp = Dispatcher()
    sync_slots = asyncio.Semaphore(2)
    dp.include_router(identity_router())

    async def send(user: int, message: str) -> None:
        await bot.send_message(user, message, request_timeout=20)

    registry_engine = None
    manager = None
    runner = None
    guest = None
    workers: list[asyncio.Task[None]] = []
    try:
        if settings.onboarding_public_url and settings.onboarding_key is not None:
            registry_engine = engine_for(settings.database_path.parent / "invitations.db")
            registry = InvitationRegistry(
                registry_engine, settings.onboarding_key.get_secret_value()
            )
            await registry.initialize()
            manager = TenantManager(owner, settings, registry, send, sync_slots)
            await manager.load()
            dp.include_router(
                invitation_router(
                    manager, settings.onboarding_public_url, settings.allowed_telegram_user_ids
                )
            )
            app = onboarding_app(registry, settings.onboarding_public_url, manager.validate)
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", settings.onboarding_port).start()
            workers.append(asyncio.create_task(repeat("срок приглашений", 60, registry.expire)))
        guest_id = settings.guest_telegram_user_id
        guest_token = settings.guest_tinvest_token
        if guest_id is not None and guest_token is not None:
            guest = await open_tenant(
                settings,
                guest_id,
                guest_token.get_secret_value(),
                settings.database_path.parent / "manual" / str(guest_id),
                send,
                sync_slots,
            )

        def resolve(user_id: int) -> MonitorBot | None:
            if guest is not None and user_id == guest_id:
                return guest.monitor
            return manager.resolve(user_id) if manager is not None else owner.owner_profile(user_id)

        dp.include_router(
            owner.router(resolve if manager is not None or guest is not None else None)
        )
        workers.extend(start_workers(owner, settings, send, sync_slots))
        await dp.start_polling(
            bot,
            allowed_updates=["message", "callback_query"],
            close_bot_session=False,
            tasks_concurrency_limit=10,
        )
    finally:
        if runner is not None:
            await runner.cleanup()
        await stop_workers(workers)
        if guest is not None:
            await guest.stop()
        if manager is not None:
            await manager.close()
        if registry_engine is not None:
            await registry_engine.dispose()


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
