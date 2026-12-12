import itertools
from collections import defaultdict
from collections.abc import Iterable
from datetime import date
from decimal import Decimal, localcontext

from .domain import ZERO


def exact_twr(subperiods: Iterable[tuple[Decimal, Decimal]]) -> Decimal | None:
    """Каждая пара ограничивает период без внешних потоков."""
    linked = Decimal(1)
    has_values = False
    for opening_after_flow, closing_before_flow in subperiods:
        if opening_after_flow <= ZERO or closing_before_flow < ZERO:
            return None
        has_values = True
        linked *= closing_before_flow / opening_after_flow
    return linked - 1 if has_values else None


def xirr(flows: Iterable[tuple[date, Decimal]]) -> Decimal | None:
    """ACT/365. Не оценивает потоки с несколькими сменами знака."""
    grouped: dict[date, Decimal] = defaultdict(Decimal)
    for at, amount in flows:
        if not amount.is_finite():
            return None
        grouped[at] += amount
    values = sorted((at, amount) for at, amount in grouped.items() if amount)
    signs = [amount > ZERO for _, amount in values]
    if sum(left != right for left, right in itertools.pairwise(signs)) != 1:
        return None

    with localcontext() as context:
        context.prec = 42
        base = values[0][0]
        scale = max(abs(amount) for _, amount in values)
        amounts = [((at - base).days / Decimal(365), amount / scale) for at, amount in values]

        def sign_at(log_growth: Decimal) -> bool:
            terms = [(-years * log_growth, amount) for years, amount in amounts]
            largest = max(exponent for exponent, _ in terms)
            return sum(amount * (exponent - largest).exp() for exponent, amount in terms) > ZERO

        # Рабочий интервал ограничен и документирован. Вне него результат отсутствует.
        left, right = Decimal(-20), Decimal(20)
        rising_side = sign_at(left)
        if rising_side == sign_at(right):
            return None
        for _ in range(140):
            middle = (left + right) / 2
            if sign_at(middle) == rising_side:
                left = middle
            else:
                right = middle
        return (((left + right) / 2).exp() - 1).quantize(Decimal("0.000000000001"))
