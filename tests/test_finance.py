from datetime import date
from decimal import Decimal

import pytest

from invest_monitor.domain import Money, bond_price, period_profit, quotation, share_valuation
from invest_monitor.returns import exact_twr, xirr


def test_signed_nano_precision() -> None:
    assert quotation({"units": "-10", "nano": -2}) == Decimal("-10.000000002")


def test_clean_and_dirty_bond_price() -> None:
    assert bond_price(
        Decimal("83.25"), Money(Decimal(1000), "RUB"), Money(Decimal("27.50"), "RUB")
    ) == (Money(Decimal("832.50"), "RUB"), Money(Decimal(860), "RUB"))


def test_shares_currency_mismatch() -> None:
    with pytest.raises(ValueError):
        share_valuation(Decimal(5), Money(Decimal(10), "USD"), Money(Decimal(10), "RUB"))


def test_flow_is_not_profit() -> None:
    assert period_profit(
        Money(Decimal(100), "RUB"), Money(Decimal(155), "RUB"), [Money(Decimal(50), "RUB")]
    ) == Money(Decimal(5), "RUB")


def test_xirr_unique_and_multiple_sign_changes() -> None:
    flows = [(date(2023, 1, 1), Decimal(-100)), (date(2024, 1, 1), Decimal(110))]
    assert xirr(flows) == Decimal("0.1")
    assert xirr(flows + [(date(2025, 1, 1), Decimal(-10))]) is None


def test_twr_chain_and_zero_capital() -> None:
    assert exact_twr([(Decimal(100), Decimal(110)), (Decimal(210), Decimal(231))]) == Decimal(".21")
    assert exact_twr([(Decimal(0), Decimal(1))]) is None
