from dataclasses import dataclass
from decimal import Decimal

from .domain import ZERO, Money, Payload, quotation


@dataclass(frozen=True)
class BrokerPerformance:
    daily_amount: Money | None
    daily_percent: Decimal | None
    current_percent: Decimal | None

    def daily_text(self, *, hide_amount: bool = False) -> str:
        percent = format_percent(self.daily_percent) if self.daily_percent is not None else ""
        if self.daily_amount is not None and not hide_amount:
            amount = format_change(self.daily_amount)
            return f"{amount} ({percent})" if percent else amount
        if percent:
            return percent
        if hide_amount:
            return "API не передал процент для выбранных счетов"
        return "API не передал результат по всем выбранным счетам"


def format_percent(value: Decimal) -> str:
    return f"{value:+.2f}%"


def format_change(money: Money) -> str:
    unit = "₽" if money.currency == "RUB" else money.currency
    return f"{money.amount:+,.2f} {unit}".replace(",", " ")


def daily_money(data: Payload) -> Money | None:
    value = data.get("dailyYield")
    return Money.parse(value) if isinstance(value, dict) and value.get("currency") else None


def read_percent(data: Payload, field: str) -> Decimal | None:
    value = data.get(field)
    return quotation(value) if isinstance(value, dict) else None


def broker_performance(portfolios: Payload) -> BrokerPerformance:
    accounts = [snapshot["portfolio"] for snapshot in portfolios.values()]
    amounts = [daily_money(account) for account in accounts]
    combined = (
        Money(sum((value.amount for value in amounts if value is not None), ZERO), "RUB")
        if amounts and all(value is not None and value.currency == "RUB" for value in amounts)
        else None
    )
    if len(accounts) == 1:
        return BrokerPerformance(
            combined,
            read_percent(accounts[0], "dailyYieldRelative"),
            read_percent(accounts[0], "expectedYield"),
        )
    return BrokerPerformance(combined, None, None)
