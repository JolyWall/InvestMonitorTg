from copy import deepcopy

import pytest
from alembic import command
from alembic.config import Config

from invest_monitor.broker import BrokerError
from invest_monitor.domain import Payload
from invest_monitor.store import Store
from invest_monitor.sync import Synchronizer


class SyntheticBroker:
    def __init__(self) -> None:
        self.access = "ACCOUNT_ACCESS_LEVEL_READ_ONLY"
        self.positions = [
            {"instrumentUid": "synthetic-1", "quantity": {"units": "2"}, "instrumentType": "share"}
        ]
        self.fail_pages = False
        self.calls: list[str] = []

    async def read(self, service: str, method: str, data: Payload) -> Payload:
        self.calls.append(method)
        if method == "GetAccounts":
            return {
                "accounts": [
                    {
                        "id": key,
                        "status": "ACCOUNT_STATUS_OPEN",
                        "accessLevel": self.access,
                        "openedDate": "2024-01-01T00:00:00Z",
                    }
                    for key in ("first", "second")
                ]
            }
        if method == "GetPortfolio":
            return {
                "accountId": data["accountId"],
                "positions": deepcopy(self.positions),
                "totalAmountPortfolio": {"units": "23", "currency": "rub"},
            }
        if method == "GetPositions":
            return {"money": []}
        if method == "GetInstrumentBy":
            return {"instrument": {"uid": "synthetic-1", "ticker": "SYNTH"}}
        if method == "GetOperationsByCursor":
            if data.get("cursor") and self.fail_pages:
                raise BrokerError("Тестовый сбой")
            if data.get("cursor"):
                return {"items": [{"id": "second-op", "date": "2024-02-02T00:00:00Z"}]}
            return {
                "hasNext": True,
                "nextCursor": "next",
                "items": [{"id": "first-op", "date": "2024-02-01T00:00:00Z"}],
            }
        raise AssertionError(method)


def test_schema_matches_migration(database) -> None:
    command.check(Config("alembic.ini"))


async def test_sync_is_atomic_and_retains_sold_positions(store: Store) -> None:
    broker = SyntheticBroker()
    sync = Synchronizer(broker, store)
    await sync.refresh()
    old = await store.latest()
    assert old is not None
    assert len(old[1]["first"]["positions"]) == 1
    assert broker.calls.count("GetInstrumentBy") == 1

    broker.positions.clear()
    broker.fail_pages = True
    with pytest.raises(BrokerError):
        await sync.refresh()
    assert await store.latest() == old
    assert set((await store.checkpoint_map()).values()) == {old[0]}

    broker.fail_pages = False
    await sync.refresh()
    latest = await store.latest()
    assert latest is not None
    assert latest[1]["first"]["positions"] == []
    assert len(await store.ledger({"first", "second"})) == 4
    assert len(await store.history(old[0])) == 2


async def test_sync_rejects_full_access(store: Store) -> None:
    broker = SyntheticBroker()
    broker.access = "ACCOUNT_ACCESS_LEVEL_FULL_ACCESS"
    with pytest.raises(BrokerError, match="чтение"):
        await Synchronizer(broker, store).refresh()
    assert broker.calls == ["GetAccounts"]
    assert await store.latest() is None
