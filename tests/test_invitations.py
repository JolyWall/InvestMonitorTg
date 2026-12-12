import re
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import Message
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet
from sqlalchemy import select, text

from invest_monitor.bot import MonitorBot, PrivateAccess
from invest_monitor.broker import BrokerError
from invest_monitor.config import Settings
from invest_monitor.invitations import InvitationRegistry, members
from invest_monitor.onboarding_web import onboarding_app
from invest_monitor.store import engine_for
from invest_monitor.tenants import TenantManager

ORIGIN = "https://connect.example.test"


@pytest.fixture
async def registry(tmp_path: Path) -> AsyncIterator[InvitationRegistry]:
    engine = engine_for(tmp_path / "invitations.db")
    value = InvitationRegistry(engine, Fernet.generate_key().decode("ascii"))
    try:
        await value.initialize()
        yield value
    finally:
        await engine.dispose()


async def stage_user(registry: InvitationRegistry, uid: int, credential: str) -> str:
    await registry.invite(uid)
    link = await registry.issue(uid)
    assert link
    assert await registry.claim(link) == uid
    code = await registry.stage(uid, link, credential)
    assert code
    return code


async def test_link_confirmation_requires_the_invited_telegram_id(
    registry: InvitationRegistry,
) -> None:
    assert await registry.issue(200) is None
    await registry.invite(100)
    link = await registry.issue(100)
    assert link
    assert await registry.claim(link) == 100
    assert await registry.claim(link) is None
    code = await registry.stage(100, link, "synthetic-read-only-key")
    assert code
    assert await registry.confirm(200, code) is None
    assert await registry.confirm(100, "000000000") is None
    assert await registry.active() == []
    profile = await registry.confirm(100, code)
    assert profile
    assert profile.token != b"synthetic-read-only-key"
    assert registry.cipher.decrypt(profile.token) == b"synthetic-read-only-key"
    assert await registry.confirm(100, code) is None
    assert await registry.issue(100) is None
    async with registry.engine.connect() as conn:
        row = (await conn.execute(select(members))).one()
        assert row.pending_token is None
        assert row.confirm_hash is None
        assert row.link_hash is None


async def test_revocation_disallows_stale_web_submission(registry: InvitationRegistry) -> None:
    await registry.invite(100)
    link = await registry.issue(100)
    assert link
    assert await registry.claim(link) == 100
    await registry.revoke(100)
    await registry.invite(100)
    assert await registry.stage(100, link, "synthetic") is None
    assert await registry.active() == []


async def test_expired_link_and_confirmation_are_cleared(
    registry: InvitationRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("invest_monitor.invitations.time", lambda: 1_000)
    code = await stage_user(registry, 100, "synthetic")
    await registry.invite(200)
    link = await registry.issue(200)
    assert link
    monkeypatch.setattr("invest_monitor.invitations.time", lambda: 1_600)
    assert await registry.claim(link) is None
    assert await registry.confirm(100, code) is None
    await registry.expire()
    async with registry.engine.connect() as conn:
        rows = (await conn.execute(select(members))).all()
        assert all(row.pending_token is None and row.link_hash is None for row in rows)


async def test_web_checks_origin_and_does_not_echo_token(registry: InvitationRegistry) -> None:
    await registry.invite(100)
    link = await registry.issue(100)
    assert link
    validate = AsyncMock()
    app = onboarding_app(registry, ORIGIN, validate)
    payload = {"link": link, "token": "synthetic-read-only-key"}
    async with TestClient(TestServer(app)) as client:
        form = await client.get("/connect")
        assert form.headers["Cache-Control"] == "no-store"
        rejected = await client.post(
            "/connect", data=payload, headers={"Origin": "https://other.example"}
        )
        assert rejected.status == 403
        validate.assert_not_awaited()

        approved = await client.post("/connect", data=payload, headers={"Origin": ORIGIN})
        assert approved.status == 200
        body = await approved.text()
        assert payload["token"] not in body
        code = re.search(r"/confirm ([0-9A-F]{8})", body)
        assert code
        assert await registry.active() == []
        assert await registry.confirm(100, code[1])
        replay = await client.post("/connect", data=payload, headers={"Origin": ORIGIN})
        assert replay.status == 410
        validate.assert_awaited_once_with(payload["token"])


async def test_web_refuses_credential_without_read_only_access(
    registry: InvitationRegistry,
) -> None:
    await registry.invite(100)
    link = await registry.issue(100)
    assert link
    validate = AsyncMock(side_effect=BrokerError("Требуется токен с правами только на чтение"))
    app = onboarding_app(registry, ORIGIN, validate)
    async with TestClient(TestServer(app)) as client:
        rejected = await client.post(
            "/connect", data={"link": link, "token": "synthetic"}, headers={"Origin": ORIGIN}
        )
        assert rejected.status == 422
    async with registry.engine.connect() as conn:
        assert (await conn.execute(select(members.c.pending_token))).scalar_one() is None


async def test_profiles_isolate_portfolios_and_disconnect_removes_access(
    registry: InvitationRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asyncio import Semaphore
    from datetime import UTC, datetime

    monkeypatch.setattr("invest_monitor.tenants.start_workers", lambda *args: [])
    settings = Settings(
        telegram_bot_token="123456:example",
        tinvest_token="owner-token",
        allowed_telegram_user_ids={1},
        default_account_ids={"owner-account"},
        database_path=tmp_path / "owner.db",
    )
    owner = MonitorBot(Mock(), Mock(), Mock(), settings)
    manager = TenantManager(owner, settings, registry, AsyncMock(), Semaphore(2))
    try:
        code = await stage_user(registry, 100, "token-a")
        assert await manager.confirm(100, code)
        code = await stage_user(registry, 200, "token-b")
        assert await manager.confirm(200, code)
        alice, bob = manager.resolve(100), manager.resolve(200)
        assert alice is not None and bob is not None
        assert manager.resolve(1) is owner
        assert manager.resolve(300) is None
        assert alice.settings.default_account_ids == bob.settings.default_account_ids == set()
        assert alice.settings.database_path != bob.settings.database_path

        await alice.store.save_sync(datetime.now(UTC), [], {"synthetic": {}}, {}, [])
        assert await alice.store.latest()
        assert await bob.store.latest() is None

        async def handler(event, data):
            return data["profile"]

        auth = PrivateAccess({1}, manager.resolve, invitations=True)
        for uid, expected in ((1, owner), (100, alice), (200, bob)):
            message = Mock(spec=Message, chat=Mock(type="private"), from_user=Mock(id=uid))
            assert await auth(handler, message, {}) is expected

        async with alice.store.engine.connect() as conn:
            assert (
                await conn.execute(text("select version_num from alembic_version"))
            ).scalar_one() == "0002"

        await manager.disconnect(100)
        assert manager.resolve(100) is None
        assert await registry.issue(100)
        assert manager.resolve(200) is bob
        await manager.disconnect(200, revoke=True)
        assert manager.resolve(200) is None
        assert await registry.issue(200) is None
    finally:
        await manager.close()


async def test_only_owner_can_invite_through_telegram(registry: InvitationRegistry) -> None:
    from datetime import UTC, datetime

    from aiogram import Bot, Dispatcher
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.types import Chat, Update, User

    from invest_monitor.onboarding_bot import invitation_router

    manager = Mock()
    manager.registry = registry
    manager.resolve.return_value = None
    dispatcher = Dispatcher()
    dispatcher.include_router(invitation_router(manager, ORIGIN, {1}))
    transport = AiohttpSession()
    transport.make_request = AsyncMock()
    bot = Bot("123456:example", session=transport)

    async def send(user: int, content: str) -> None:
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=user,
                message=Message(
                    message_id=user,
                    date=datetime.now(UTC),
                    chat=Chat(id=user, type="private"),
                    from_user=User(id=user, is_bot=False, first_name="Тест"),
                    text=content,
                ),
            ),
        )

    await send(2, "/invite 200")
    assert await registry.issue(200) is None
    await send(1, "/invite 200")
    assert await registry.issue(200) is not None
    await send(200, "/connect")
    method = transport.make_request.await_args.args[1]
    url = method.reply_markup.inline_keyboard[0][0].url
    assert url.startswith(f"{ORIGIN}/connect#")
    assert method.protect_content


async def test_manual_guest_uses_separate_profile_without_web(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogram import Dispatcher

    from invest_monitor.main import serve

    settings = Settings(
        telegram_bot_token="123456:example",
        tinvest_token="owner-token",
        allowed_telegram_user_ids={1},
        default_account_ids={"owner-account"},
        guest_telegram_user_id=2,
        guest_tinvest_token="guest-token",
        database_path=tmp_path / "owner.db",
    )
    owner = MonitorBot(Mock(), Mock(), Mock(), settings)
    router = Mock(wraps=owner.router)
    monkeypatch.setattr(owner, "router", router)
    monkeypatch.setattr("invest_monitor.main.start_workers", lambda *args: [])
    monkeypatch.setattr("invest_monitor.tenants.start_workers", lambda *args: [])
    monkeypatch.setattr("invest_monitor.main.web.AppRunner", Mock(side_effect=AssertionError))

    async def polling(dispatcher, bot, **kwargs):
        resolver = router.call_args.args[0]
        assert resolver(1) is owner
        guest = resolver(2)
        assert guest is not None and guest is not owner
        assert resolver(3) is None
        assert guest.settings.allowed_telegram_user_ids == {2}
        assert guest.settings.default_account_ids == set()
        assert guest.broker.token == "guest-token"
        assert guest.settings.database_path == tmp_path / "manual" / "2" / "portfolio.db"

    monkeypatch.setattr(Dispatcher, "start_polling", polling)
    await serve(Mock(), owner, settings)
    assert not (tmp_path / "invitations.db").exists()
