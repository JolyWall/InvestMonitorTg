from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from .domain import ZERO, Money, Payload, period_profit

DEPOSITS = {"INPUT", "INPUT_SWIFT", "INPUT_ACQUIRING", "INP_MULTI"}
WITHDRAWALS = {"OUTPUT", "OUTPUT_SWIFT", "OUTPUT_ACQUIRING", "OUT_MULTI"}
PORTFOLIO_OPERATIONS = {
    "BOND_TAX",
    "OVERNIGHT",
    "TAX",
    "BOND_REPAYMENT_FULL",
    "DIVIDEND_TAX",
    "BOND_REPAYMENT",
    "TAX_CORRECTION",
    "SERVICE_FEE",
    "BENEFIT_TAX",
    "MARGIN_FEE",
    "BUY",
    "SELL_MARGIN",
    "BROKER_FEE",
    "BUY_MARGIN",
    "DIVIDEND",
    "SELL",
    "COUPON",
    "SUCCESS_FEE",
    "ACCRUING_VARMARGIN",
    "WRITING_OFF_VARMARGIN",
    "DELIVERY_BUY",
    "DELIVERY_SELL",
    "TRACK_MFEE",
    "TRACK_PFEE",
    "TAX_PROGRESSIVE",
    "BOND_TAX_PROGRESSIVE",
    "DIVIDEND_TAX_PROGRESSIVE",
    "BENEFIT_TAX_PROGRESSIVE",
    "TAX_CORRECTION_PROGRESSIVE",
    "TAX_REPO_PROGRESSIVE",
    "TAX_REPO",
    "TAX_REPO_HOLD",
    "TAX_REPO_REFUND",
    "TAX_REPO_HOLD_PROGRESSIVE",
    "TAX_REPO_REFUND_PROGRESSIVE",
    "TAX_CORRECTION_COUPON",
    "CASH_FEE",
    "OUT_FEE",
    "OUT_STAMP_DUTY",
    "OUTPUT_PENALTY",
    "ADVICE_FEE",
    "OVER_COM",
    "OVER_INCOME",
    "OPTION_EXPIRATION",
}


@dataclass(frozen=True)
class PeriodResult:
    amount: Decimal | None
    reason: str = ""

    def format(self) -> str:
        if self.amount is None:
            return f"нет оценки · {self.reason}"
        return f"{self.amount:+,.2f} ₽".replace(",", " ")


def investment_result(
    opening: Decimal,
    closing: Decimal,
    operations: Iterable[tuple[str, Payload]],
    *,
    funded_accounts: frozenset[str] = frozenset(),
) -> PeriodResult:
    flows = []
    deposits = set()
    for account, operation in operations:
        operation_type = str(operation.get("type", "")).removeprefix("OPERATION_TYPE_")
        if operation_type in PORTFOLIO_OPERATIONS:
            continue
        if operation_type not in DEPOSITS | WITHDRAWALS:
            return PeriodResult(None, "в истории есть операции с неопределённым денежным потоком")
        if not operation.get("payment"):
            return PeriodResult(None, "не указана сумма пополнения или вывода")
        payment = Money.parse(operation["payment"])
        if payment.currency != "RUB":
            return PeriodResult(None, "есть пополнения или выводы в другой валюте")
        if operation_type in DEPOSITS and payment.amount > ZERO:
            deposits.add(account)
        elif operation_type in DEPOSITS and payment.amount < ZERO:
            return PeriodResult(None, "в истории есть пополнение с отрицательной суммой")
        elif operation_type in WITHDRAWALS and payment.amount > ZERO:
            return PeriodResult(None, "в истории есть вывод с положительной суммой")
        flows.append(payment)

    if not funded_accounts <= deposits:
        return PeriodResult(None, "нет истории пополнений по всем счетам с капиталом")
    profit = period_profit(Money(opening, "RUB"), Money(closing, "RUB"), flows)
    return PeriodResult(profit.amount)
