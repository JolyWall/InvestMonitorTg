import asyncio
import json
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from time import monotonic

from .broker import INSTRUMENTS, MARKET, Broker, BrokerError
from .domain import Payload, timestamp

PAYMENT_REQUESTS = {
    "bond": ("GetBondCoupons", "events", "couponDate", "payOneBond"),
    "share": ("GetDividends", "dividends", "recordDate", "dividendNet"),
}


class MarketPages:
    """Short-lived cache and bounded concurrency for interactive market requests."""

    def __init__(self, broker: Broker) -> None:
        self.broker = broker
        self.slots = asyncio.Semaphore(4)
        self.cache: OrderedDict[tuple[str, str, str], tuple[float, Payload]] = OrderedDict()

    async def read(self, service: str, method: str, body: Payload, ttl: int) -> Payload:
        key = (service, method, json.dumps(body, sort_keys=True))
        cached = self.cache.get(key)
        if cached and cached[0] > monotonic():
            self.cache.move_to_end(key)
            return cached[1]

        try:
            async with asyncio.timeout(10), self.slots:
                cached = self.cache.get(key)
                if cached and cached[0] > monotonic():
                    self.cache.move_to_end(key)
                    return cached[1]
                data = await self.broker.read(service, method, body)
        except TimeoutError:
            raise BrokerError("Брокер не ответил вовремя. Попробуйте ещё раз.") from None

        self.cache[key] = (monotonic() + ttl, data)
        self.cache.move_to_end(key)
        if len(self.cache) > 256:
            self.cache.popitem(last=False)
        return data

    async def instrument(self, uid: str, kind: str | None = None) -> Payload:
        method = {"bond": "BondBy", "share": "ShareBy"}.get(kind or "", "GetInstrumentBy")
        data = await self.read(
            INSTRUMENTS, method, {"idType": "INSTRUMENT_ID_TYPE_UID", "id": uid}, 3600
        )
        return data["instrument"]

    async def quote(self, uid: str) -> Payload | None:
        data = await self.read(MARKET, "GetLastPrices", {"instrumentId": [uid]}, 60)
        return next(
            (row for row in data.get("lastPrices", []) if row.get("instrumentUid") == uid), None
        )

    async def payment_events(
        self, figi: str, kind: str, start: datetime
    ) -> list[tuple[datetime, Payload]]:
        method, rows, date_key, amount_key = PAYMENT_REQUESTS[kind]
        data = await self.read(
            INSTRUMENTS,
            method,
            {
                "figi": figi,
                "from": start.isoformat(),
                "to": (start + timedelta(days=90)).isoformat(),
            },
            600,
        )
        return [
            (timestamp(row[date_key]), row[amount_key])
            for row in data.get(rows, [])
            if row.get(date_key) and row.get(amount_key)
        ]

    async def candles(self, uid: str) -> list[Payload]:
        end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        data = await self.read(
            MARKET,
            "GetCandles",
            {
                "instrumentId": uid,
                "from": (end - timedelta(days=90)).isoformat(),
                "to": end.isoformat(),
                "interval": "CANDLE_INTERVAL_DAY",
            },
            300,
        )
        return sorted(
            (
                row
                for row in data.get("candles", [])
                if row.get("isComplete") and row.get("close") and row.get("time")
            ),
            key=lambda row: row["time"],
        )
