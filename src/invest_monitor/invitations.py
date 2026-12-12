from dataclasses import dataclass
from hashlib import sha256
from secrets import token_hex, token_urlsafe
from time import time

from cryptography.fernet import Fernet
from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    delete,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncEngine

LINK_TTL = 600
CONFIRM_TTL = 600
CONFIRM_ATTEMPTS = 5

metadata = MetaData()
members = Table(
    "invited_users",
    metadata,
    Column("user_id", Integer, primary_key=True),
    Column("profile_id", String, unique=True),
    Column("token", LargeBinary),
    Column("link_hash", String, unique=True),
    Column("link_expires", Integer),
    Column("claimed", Boolean, nullable=False, default=False),
    Column("pending_token", LargeBinary),
    Column("confirm_hash", String),
    Column("confirm_expires", Integer),
    Column("confirm_attempts", Integer, nullable=False, default=0),
)

CLEAR_LINK = {"link_hash": None, "link_expires": None, "claimed": False}
CLEAR_CONFIRM = {
    "pending_token": None,
    "confirm_hash": None,
    "confirm_expires": None,
    "confirm_attempts": 0,
}


def digest(value: str) -> str:
    return sha256(value.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Profile:
    user_id: int
    profile_id: str
    token: bytes


class InvitationRegistry:
    def __init__(self, engine: AsyncEngine, key: str) -> None:
        self.engine = engine
        self.cipher = Fernet(key.encode("ascii"))

    async def initialize(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        await self.expire()

    async def expire(self) -> None:
        now = int(time())
        async with self.engine.begin() as conn:
            await conn.execute(
                update(members).where(members.c.link_expires <= now).values(**CLEAR_LINK)
            )
            await conn.execute(
                update(members).where(members.c.confirm_expires <= now).values(**CLEAR_CONFIRM)
            )

    async def invite(self, user_id: int) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(insert(members).values(user_id=user_id).on_conflict_do_nothing())

    async def issue(self, user_id: int) -> str | None:
        link = token_urlsafe(32)
        async with self.engine.begin() as conn:
            result = await conn.execute(
                update(members)
                .where(members.c.user_id == user_id, members.c.profile_id.is_(None))
                .values(
                    link_hash=digest(link),
                    link_expires=int(time()) + LINK_TTL,
                    claimed=False,
                    **CLEAR_CONFIRM,
                )
                .returning(members.c.user_id)
            )
            return link if result.scalar_one_or_none() is not None else None

    async def claim(self, link: str) -> int | None:
        async with self.engine.begin() as conn:
            result = await conn.execute(
                update(members)
                .where(
                    members.c.link_hash == digest(link),
                    members.c.link_expires > int(time()),
                    members.c.claimed.is_(False),
                    members.c.profile_id.is_(None),
                )
                .values(claimed=True)
                .returning(members.c.user_id)
            )
            return result.scalar_one_or_none()

    async def stage(self, user_id: int, link: str, token: str) -> str | None:
        code = token_hex(4).upper()
        now = int(time())
        async with self.engine.begin() as conn:
            result = await conn.execute(
                update(members)
                .where(
                    members.c.user_id == user_id,
                    members.c.link_hash == digest(link),
                    members.c.link_expires > now,
                    members.c.claimed.is_(True),
                    members.c.profile_id.is_(None),
                )
                .values(
                    pending_token=self.cipher.encrypt(token.encode("ascii")),
                    confirm_hash=digest(code),
                    confirm_expires=now + CONFIRM_TTL,
                    confirm_attempts=0,
                    **CLEAR_LINK,
                )
                .returning(members.c.user_id)
            )
            return code if result.scalar_one_or_none() is not None else None

    async def confirm(self, user_id: int, code: str) -> Profile | None:
        code_hash = digest(code)
        pending = (
            (members.c.user_id == user_id)
            & members.c.profile_id.is_(None)
            & (members.c.confirm_expires > int(time()))
            & (members.c.confirm_attempts < CONFIRM_ATTEMPTS)
            & members.c.pending_token.is_not(None)
        )
        async with self.engine.begin() as conn:
            result = await conn.execute(
                update(members)
                .where(pending, members.c.confirm_hash == code_hash)
                .values(
                    profile_id=token_hex(16),
                    token=members.c.pending_token,
                    **CLEAR_CONFIRM,
                )
                .returning(members.c.profile_id, members.c.token)
            )
            row = result.first()
            if row:
                return Profile(user_id, row.profile_id, row.token)
            await conn.execute(
                update(members)
                .where(pending, members.c.confirm_hash != code_hash)
                .values(confirm_attempts=members.c.confirm_attempts + 1)
            )
            await conn.execute(
                update(members)
                .where(members.c.user_id == user_id, members.c.confirm_attempts >= CONFIRM_ATTEMPTS)
                .values(**CLEAR_CONFIRM)
            )
        return None

    async def active(self) -> list[Profile]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(members.c.user_id, members.c.profile_id, members.c.token).where(
                    members.c.profile_id.is_not(None), members.c.token.is_not(None)
                )
            )
            return [Profile(row.user_id, row.profile_id, row.token) for row in rows]

    async def disconnect(self, user_id: int) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                update(members)
                .where(members.c.user_id == user_id)
                .values(profile_id=None, token=None, **CLEAR_LINK, **CLEAR_CONFIRM)
            )

    async def revoke(self, user_id: int) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(delete(members).where(members.c.user_id == user_id))
