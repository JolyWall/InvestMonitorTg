from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

ZERO = Decimal(0)
NANO = Decimal("0.000000001")
Payload = dict[str, Any]


def quotation(value: Payload) -> Decimal:
    return Decimal(int(value.get("units", 0))) + Decimal(int(value.get("nano", 0))) * NANO


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str

    @classmethod
    def parse(cls, value: Payload) -> "Money":
        currency = str(value["currency"]).upper()
        if not currency:
            raise ValueError("Валюта отсутствует")
        return cls(quotation(value), currency)

    def format(self) -> str:
        return f"{self.amount:,.2f} {self.currency}".replace(",", " ")


def total_by_currency(values: Iterable[Money]) -> dict[str, Decimal]:
    result: dict[str, Decimal] = {}
    for value in values:
        result[value.currency] = result.get(value.currency, ZERO) + value.amount
    return result


@dataclass(frozen=True)
class PositionValuation:
    market: Money
    unrealized: Money
    return_percent: Decimal | None


def share_valuation(quantity: Decimal, price: Money, average: Money) -> PositionValuation:
    if price.currency != average.currency:
        raise ValueError("Валюты цены и себестоимости различаются")
    cost = quantity * average.amount
    market = quantity * price.amount
    profit = market - cost
    return PositionValuation(
        Money(market, price.currency),
        Money(profit, price.currency),
        profit * 100 / cost if cost > ZERO else None,
    )


def bond_price(percent: Decimal, nominal: Money, accrued: Money) -> tuple[Money, Money]:
    if nominal.currency != accrued.currency:
        raise ValueError("Валюты номинала и НКД различаются")
    if nominal.amount <= ZERO:
        raise ValueError("Номинал должен быть положительным")
    clean = percent * nominal.amount / 100
    return Money(clean, nominal.currency), Money(clean + accrued.amount, nominal.currency)


def period_profit(opening: Money, closing: Money, flows: Iterable[Money]) -> Money:
    if opening.currency != closing.currency:
        raise ValueError("Валюты оценок различаются")
    amounts = total_by_currency(flows)
    if set(amounts) - {opening.currency}:
        raise ValueError("Валюты денежных потоков различаются")
    return Money(
        closing.amount - opening.amount - amounts.get(opening.currency, ZERO), opening.currency
    )


def max_drawdown(values: Iterable[Decimal]) -> Decimal | None:
    peak = ZERO
    worst = ZERO
    for value in values:
        if value <= ZERO:
            return None
        peak = max(peak, value)
        worst = max(worst, (peak - value) / peak)
    return worst if peak > ZERO else None


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Часовой пояс отсутствует")
    return parsed
