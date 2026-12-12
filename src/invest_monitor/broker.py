import asyncio
import random
import ssl
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Protocol, cast

import aiohttp

from .domain import Payload

BASE_URL = "https://invest-public-api.tinkoff.ru/rest"
PACKAGE = "tinkoff.public.invest.api.contract.v1"
USERS = "UsersService"
OPERATIONS = "OperationsService"
INSTRUMENTS = "InstrumentsService"
MARKET = "MarketDataService"
METHODS = frozenset(
    {
        (USERS, "GetAccounts"),
        (OPERATIONS, "GetPortfolio"),
        (OPERATIONS, "GetPositions"),
        (OPERATIONS, "GetOperationsByCursor"),
        (INSTRUMENTS, "GetInstrumentBy"),
        (INSTRUMENTS, "FindInstrument"),
        (INSTRUMENTS, "BondBy"),
        (INSTRUMENTS, "ShareBy"),
        (INSTRUMENTS, "GetBondCoupons"),
        (INSTRUMENTS, "GetDividends"),
        (INSTRUMENTS, "TradingSchedules"),
        (MARKET, "GetClosePrices"),
        (MARKET, "GetLastPrices"),
        (MARKET, "GetCandles"),
    }
)


def broker_session(ca_file: Path | None) -> aiohttp.ClientSession:
    if ca_file is None:
        return aiohttp.ClientSession(trust_env=True)

    context = ssl.create_default_context()
    context.load_verify_locations(cafile=ca_file)
    # A custom CA must never be used to authenticate an HTTPS proxy.
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=context), trust_env=False)


class BrokerError(Exception):
    pass


class Broker(Protocol):
    async def read(self, service: str, method: str, data: Payload) -> Payload: ...


class TInvest:
    def __init__(self, session: aiohttp.ClientSession, token: str) -> None:
        self.session = session
        self.token = token

    async def read(self, service: str, method: str, data: Payload) -> Payload:
        if (service, method) not in METHODS:
            raise ValueError("Метод вне списка разрешённых")
        url = f"{BASE_URL}/{PACKAGE}.{service}/{method}"
        for attempt in range(3):
            retry_after = 0.0
            try:
                async with self.session.post(
                    url,
                    json=data,
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=aiohttp.ClientTimeout(total=20),
                    allow_redirects=False,
                ) as response:
                    if response.status == 200:
                        body = await response.json()
                        if not isinstance(body, dict):
                            raise BrokerError("Некорректный ответ брокера")
                        return cast(Payload, body)
                    if response.status not in {429, 500, 502, 503, 504}:
                        raise BrokerError(f"API брокера вернул HTTP {response.status}")
                    retry_after = max(
                        (
                            int(value)
                            for name in ("Retry-After", "x-ratelimit-reset")
                            if (value := response.headers.get(name, "")).isascii()
                            and value.isdecimal()
                            and len(value) <= 10
                        ),
                        default=0,
                    )
            except (TimeoutError, aiohttp.ClientError):
                pass
            if retry_after > 30 or attempt == 2:
                break
            await asyncio.sleep(max(retry_after, 2**attempt + random.random()))
        raise BrokerError("API брокера временно недоступен")


async def operations(
    broker: Broker, account_id: str, start: datetime, end: datetime
) -> AsyncIterator[Payload]:
    cursors: set[str] = set()
    request = {
        "accountId": account_id,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "limit": 1000,
        "state": "OPERATION_STATE_EXECUTED",
    }
    for _ in range(1000):
        response = await broker.read(OPERATIONS, "GetOperationsByCursor", request)
        for operation in response.get("items", []):
            yield operation
        if not response.get("hasNext"):
            return
        cursor = str(response["nextCursor"])
        if not cursor or cursor in cursors:
            raise BrokerError("Брокер вернул повторяющийся курсор")
        cursors.add(cursor)
        request["cursor"] = cursor
    raise BrokerError("Превышен лимит страниц операций")
