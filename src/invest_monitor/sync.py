import asyncio
from datetime import UTC, datetime, timedelta

from .broker import INSTRUMENTS, OPERATIONS, USERS, Broker, BrokerError, operations
from .domain import Money, Payload, quotation, timestamp
from .store import Store


async def available_accounts(broker: Broker) -> list[Payload]:
    listed = (await broker.read(USERS, "GetAccounts", {})).get("accounts", [])
    if any(a.get("accessLevel") == "ACCOUNT_ACCESS_LEVEL_FULL_ACCESS" for a in listed):
        raise BrokerError("Требуется токен с правами только на чтение")
    selected = [
        a
        for a in listed
        if a.get("accessLevel") == "ACCOUNT_ACCESS_LEVEL_READ_ONLY"
        and a.get("status") == "ACCOUNT_STATUS_OPEN"
    ]
    if not selected:
        raise BrokerError("Доступных открытых счетов с правами на чтение нет")
    return selected


class Synchronizer:
    def __init__(self, broker: Broker, store: Store, overlap_days: int = 14) -> None:
        self.broker = broker
        self.store = store
        self.overlap = timedelta(days=overlap_days)
        self.lock = asyncio.Lock()

    async def refresh(self) -> None:
        if self.lock.locked():
            raise BrokerError("Синхронизация уже выполняется")
        async with self.lock:
            async with asyncio.timeout(600):
                await self._refresh()

    async def _refresh(self) -> None:
        at = datetime.now(UTC)
        selected = await available_accounts(self.broker)
        previous = await self.store.checkpoint_map()
        cached = await self.store.instruments()
        portfolios: Payload = {}
        ledger: dict[str, list[Payload]] = {}
        updated: dict[str, Payload] = {}
        for account in selected:
            key = str(account["id"])
            opened = timestamp(account["openedDate"])
            start = (
                max(opened, timestamp(previous[key]) - self.overlap) if key in previous else opened
            )
            portfolio = await self.broker.read(
                OPERATIONS, "GetPortfolio", {"accountId": key, "currency": "RUB"}
            )
            if portfolio.get("accountId") != key:
                raise BrokerError("Ответ брокера относится к другому счёту")
            if Money.parse(portfolio["totalAmountPortfolio"]).currency != "RUB":
                raise BrokerError("Валюта оценки портфеля отличается от RUB")
            cash = await self.broker.read(OPERATIONS, "GetPositions", {"accountId": key})
            positions = []
            for position in portfolio.get("positions", []):
                if not quotation(position["quantity"]):
                    continue
                uid = position.get("instrumentUid")
                instrument = updated.get(uid)
                if instrument is None and uid and uid in cached:
                    seen_at, data = cached[uid]
                    if at - timestamp(seen_at) < timedelta(days=1):
                        instrument = data
                if instrument is None and uid:
                    try:
                        response = await self.broker.read(
                            INSTRUMENTS,
                            "GetInstrumentBy",
                            {
                                "idType": "INSTRUMENT_ID_TYPE_UID",
                                "id": uid,
                            },
                        )
                        if response["instrument"]["uid"] == uid:
                            instrument = updated[uid] = response["instrument"]
                    except BrokerError:
                        instrument = cached[uid][1] if uid in cached else None
                positions.append({**position, "instrument": instrument})
            portfolios[key] = {
                "account": account,
                "portfolio": portfolio,
                "positions": positions,
                "cash": cash,
            }
            ledger[key] = [op async for op in operations(self.broker, key, start, at)]
        await self.store.save_sync(at, selected, portfolios, ledger, list(updated.values()))
