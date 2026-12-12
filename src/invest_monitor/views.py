from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .domain import Money, Payload, quotation, share_valuation, timestamp, total_by_currency

ASSETS = {
    "totalAmountShares": "Акции",
    "totalAmountBonds": "Облигации",
    "totalAmountEtf": "Фонды",
    "totalAmountCurrencies": "Валюты",
    "totalAmountFutures": "Фьючерсы",
    "totalAmountOptions": "Опционы",
    "totalAmountSp": "Структурные ноты",
}


def scope_for(portfolios: Payload, selected: set[str] | None) -> set[str]:
    return set(portfolios) if selected is None else selected & portfolios.keys()


def select_portfolios(portfolios: Payload, scope: set[str]) -> Payload:
    return {key: account for key, account in portfolios.items() if key in scope}


def totals(portfolios: Payload, field: str = "totalAmountPortfolio") -> dict[str, Decimal]:
    return total_by_currency(
        Money.parse(row["portfolio"][field])
        for row in portfolios.values()
        if field in row["portfolio"]
    )


def format_totals(values: dict[str, Decimal]) -> str:
    return " · ".join(Money(amount, code).format() for code, amount in sorted(values.items()))


def local_time(at: str, tz: ZoneInfo) -> str:
    return timestamp(at).astimezone(tz).strftime("%d.%m.%Y %H:%M %Z")


def headline(at: str, portfolios: Payload, tz: ZoneInfo) -> str:
    if not portfolios:
        return "В выбранной группе нет доступных счетов."
    return f"Портфель · {local_time(at, tz)}\nКапитал по данным брокера: {format_totals(totals(portfolios))}"


def summary(at: str, portfolios: Payload, tz: ZoneInfo) -> str:
    lines = [headline(at, portfolios, tz)]
    for field, label in ASSETS.items():
        values = totals(portfolios, field)
        if values and any(values.values()):
            lines.append(f"{label}: {format_totals(values)}")
    if portfolios:
        free: list[Money] = []
        blocked: list[Money] = []
        known_cash = False
        for row in portfolios.values():
            if "money" in row["cash"]:
                known_cash = True
                free.extend(Money.parse(value) for value in row["cash"]["money"])
            blocked.extend(Money.parse(value) for value in row["cash"].get("blocked", []))
        lines.append(
            "Денежные позиции: "
            + (format_totals(total_by_currency(free)) or ("0" if known_cash else "нет данных"))
        )
        if blocked:
            lines.append("Заблокировано: " + format_totals(total_by_currency(blocked)))
        lines.append(f"Счетов: {len(portfolios)}")
    return "\n".join(lines)


def position_items(portfolios: Payload, kind: str | None = None) -> list[tuple[str, Payload]]:
    return [
        (row["account"].get("name") or key, position)
        for key, row in portfolios.items()
        for position in row["positions"]
        if kind is None or position.get("instrumentType") == kind
    ]


def position_label(position: Payload) -> str:
    instrument = position.get("instrument") or {}
    return instrument.get("ticker") or position.get("figi") or position.get("instrumentUid", "—")


def valuation_text(position: Payload) -> list[str]:
    names = {
        "averagePositionPrice": "Средняя цена брокера",
        "averagePositionPriceFifo": "Средняя по FIFO брокера",
        "currentPrice": "Цена брокера за штуку",
        "currentNkd": "Текущий НКД за штуку",
    }
    lines = [f"Количество: {quotation(position['quantity']):f} шт."]
    for name, label in names.items():
        if position.get(name):
            lines.append(f"{label}: {Money.parse(position[name]).format()}")
    current, average = position.get("currentPrice"), position.get("averagePositionPrice")
    if position.get("instrumentType") == "share" and current and average:
        price, cost = Money.parse(current), Money.parse(average)
        if price.currency == cost.currency:
            value = share_valuation(quotation(position["quantity"]), price, cost)
            lines.extend(
                [
                    f"Рыночная стоимость: {value.market.format()}",
                    f"Нереализованный результат без выплат: {value.unrealized.format()}",
                ]
            )
            if value.return_percent is not None:
                lines.append(f"Доходность позиции без выплат: {value.return_percent:+.2f}%")
    return lines


def card(
    data: Payload, positions: list[tuple[str, Payload]], quote: Payload | None, tz: ZoneInfo
) -> str:
    uid = data.get("uid")
    lines = [f"{data.get('ticker', '—')} · {data.get('name', 'Инструмент')}"]
    for field, label in {
        "isin": "ISIN",
        "figi": "FIGI",
        "sector": "Отрасль",
        "exchange": "Площадка",
        "lot": "Лот",
        "currency": "Валюта",
        "maturityDate": "Погашение",
    }.items():
        if data.get(field):
            lines.append(f"{label}: {data[field]}")
    if data.get("nominal"):
        lines.append("Номинал: " + Money.parse(data["nominal"]).format())
    if quote and quote.get("price") and quote.get("time"):
        price = quotation(quote["price"])
        unit = "%" if data.get("instrumentType") == "bond" else data.get("currency", "")
        lines.append(f"Последняя сделка: {price:f} {unit} · {local_time(quote['time'], tz)}")
    else:
        lines.append("Последняя рыночная котировка недоступна.")
    owned = [(name, p) for name, p in positions if uid and p.get("instrumentUid") == uid]
    if not owned:
        lines.append("Открытой позиции на выбранных счетах нет.")
    for name, position in owned:
        lines += ["", name, *valuation_text(position)]
    return "\n".join(lines)


def payment_summary(items: Iterable[tuple[str, Payload]], kind: str) -> str:
    values = [
        Money.parse(item["payment"])
        for _, item in items
        if item.get("type") == f"OPERATION_TYPE_{kind}" and item.get("payment")
    ]
    return format_totals(total_by_currency(values)) or "нет записей"


def history_points(
    rows: Iterable[tuple[str, Payload]], scope: set[str]
) -> list[tuple[datetime, Decimal]]:
    return [
        (timestamp(at), totals(select_portfolios(data, scope))["RUB"])
        for at, data in rows
        if scope and scope.issubset(data)
    ]


def change_text(points: list[tuple[datetime, Decimal]], *, hide_amount: bool = False) -> str:
    if len(points) < 2:
        return "Для сравнения нужны два снимка по одному набору счетов."
    start, first = points[0]
    end, last = points[-1]
    result = f"Изменение капитала с {start:%d.%m.%Y} по {end:%d.%m.%Y}: "
    percent = f"{(last / first - 1) * 100:+.2f}%" if first > 0 else None
    if hide_amount:
        result += percent or "нет данных для процентной оценки"
    else:
        result += Money(last - first, "RUB").format()
        if percent is not None:
            result += f" ({percent})"
    return result + "\nИзменение включает пополнения и выводы."
