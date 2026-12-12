import asyncio
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from .bot import MonitorBot
from .broker import TInvest, broker_session
from .config import Settings
from .delivery import recover
from .invitations import InvitationRegistry, Profile
from .runtime import SendMessage, start_workers, stop_workers
from .store import Store, engine_for
from .sync import Synchronizer, available_accounts


def upgrade_database(connection: Connection) -> None:
    project = Path(__file__).resolve().parents[2]
    config = Config(str(project / "alembic.ini"))
    config.attributes["connection"] = connection
    command.upgrade(config, "head")


@dataclass(frozen=True)
class Tenant:
    monitor: MonitorBot
    engine: AsyncEngine
    session: aiohttp.ClientSession
    workers: list[asyncio.Task[None]]

    async def stop(self) -> None:
        for task in self.monitor.handlers:
            task.cancel()
        await asyncio.gather(*self.monitor.handlers, return_exceptions=True)
        await stop_workers(self.workers)
        await self.session.close()
        await self.engine.dispose()


async def open_tenant(
    base_settings: Settings,
    user_id: int,
    token: str,
    folder: Path,
    send: SendMessage,
    sync_slots: asyncio.Semaphore,
) -> Tenant:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = base_settings.model_copy(
        update={
            "database_path": folder / "portfolio.db",
            "tinvest_token": SecretStr(token),
            "guest_telegram_user_id": None,
            "guest_tinvest_token": None,
            "allowed_telegram_user_ids": {user_id},
            "default_account_ids": set(),
            "report_mode": "off",
        }
    )
    engine = engine_for(settings.database_path)
    session = broker_session(settings.tinvest_ca_file)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(upgrade_database)
        store = Store(engine)
        await recover(store)
        broker = TInvest(session, token)
        sync = Synchronizer(broker, store, settings.operation_overlap_days)
        monitor = MonitorBot(store, broker, sync, settings)
        workers = start_workers(monitor, settings, send, sync_slots)
        return Tenant(monitor, engine, session, workers)
    except BaseException:
        await session.close()
        await engine.dispose()
        raise


class TenantManager:
    def __init__(
        self,
        owner: MonitorBot,
        settings: Settings,
        registry: InvitationRegistry,
        send: SendMessage,
        sync_slots: asyncio.Semaphore,
    ) -> None:
        self.owner = owner
        self.settings = settings
        self.registry = registry
        self.send = send
        self.sync_slots = sync_slots
        self.profiles: dict[int, Tenant] = {}
        self.lock = asyncio.Lock()
        self.workspace = settings.database_path.parent / "invited"

    def resolve(self, user_id: int) -> MonitorBot | None:
        if user_id in self.settings.allowed_telegram_user_ids:
            return self.owner
        tenant = self.profiles.get(user_id)
        return tenant.monitor if tenant else None

    async def validate(self, token: str) -> None:
        async with broker_session(self.settings.tinvest_ca_file) as session:
            await available_accounts(TInvest(session, token))

    async def load(self) -> None:
        for profile in await self.registry.active():
            if profile.user_id not in self.settings.allowed_telegram_user_ids:
                await self.start(profile)

    async def start(self, profile: Profile) -> None:
        token = self.registry.cipher.decrypt(profile.token).decode("ascii")
        if len(profile.profile_id) != 32 or any(
            c not in "0123456789abcdef" for c in profile.profile_id
        ):
            raise ValueError("Повреждён идентификатор профиля")
        self.profiles[profile.user_id] = await open_tenant(
            self.settings,
            profile.user_id,
            token,
            self.workspace / profile.profile_id,
            self.send,
            self.sync_slots,
        )

    async def confirm(self, user: int, code: str) -> bool:
        async with self.lock:
            profile = await self.registry.confirm(user, code)
            if profile is None:
                return False
            try:
                await self.start(profile)
            except Exception:
                await self.registry.disconnect(user)
                raise
            return True

    async def disconnect(self, user: int, *, revoke: bool = False) -> None:
        async with self.lock:
            if revoke:
                await self.registry.revoke(user)
            else:
                await self.registry.disconnect(user)
            tenant = self.profiles.pop(user, None)
            if tenant:
                await tenant.stop()

    async def close(self) -> None:
        async with self.lock:
            profiles, self.profiles = self.profiles, {}
            await asyncio.gather(*(tenant.stop() for tenant in profiles.values()))
