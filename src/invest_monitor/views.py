from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from aiogram.utils.formatting import Bold, Italic, Text, as_list

from .domain import (
    ZERO,
    Money,
    Payload,
    PositionValuation,
    quotation,
    share_valuation,
    timestamp,
    total_by_currency,
)
from .performance import daily_money, format_change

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


def field(label: str, value: str) -> Text:
    return Text(label, " · ", Bold(value))


def summary(at: str, portfolios: Payload, tz: ZoneInfo, title: str, results: Text) -> Text:
    if not portfolios:
        return as_list(Bold(title), "В выбранной группе нет доступных счетов.")
    lines: list[str | Text] = [
        Bold(title),
        Italic(f"Снимок · {local_time(at, tz)}"),
        "",
        field("Капитал", format_totals(totals(portfolios))),
        "",
        results,
        "",
        Bold("Состав портфеля"),
    ]
    for key, label in ASSETS.items():
        values = totals(portfolios, key)
        if values and any(values.values()):
            lines.append(field(label, format_totals(values)))
    free: list[Money] = []
    blocked: list[Money] = []
    known_cash = False
    for row in portfolios.values():
        if "money" in row["cash"]:
            known_cash = True
            free.extend(Money.parse(value) for value in row["cash"]["money"])
        blocked.extend(Money.parse(value) for value in row["cash"].get("blocked", []))
    cash = format_totals(total_by_currency(free)) or ("0" if known_cash else "нет данных")
    lines.append(field("Денежные позиции", cash))
    if blocked:
        lines.append(field("Заблокировано", format_totals(total_by_currency(blocked))))
    lines.append(Italic(f"Счетов · {len(portfolios)}"))
    return as_list(*lines)


def position_items(portfolios: Payload, kind: str | None = None) -> list[tuple[str, Payload]]:
    return [
        (row["account"].get("name") or key, position)
        for key, row in portfolios.items()
        for position in row["positions"]
        if kind is None or position.get("instrumentType") == kind
    ]


def instrument_label(instrument: Payload, fallback: str = "Инструмент") -> str:
    fields = (
        ("name", "ticker") if instrument.get("instrumentType") == "bond" else ("ticker", "name")
    )
    return next((str(instrument[key]) for key in fields if instrument.get(key)), fallback)


def position_label(position: Payload) -> str:
    instrument = {
        "instrumentType": position.get("instrumentType"),
        **(position.get("instrument") or {}),
    }
    return instrument_label(
        instrument, position.get("figi") or position.get("instrumentUid") or "—"
    )


def compact_number(value: Decimal) -> str:
    return format(value.normalize(), "f")


def position_valuation(position: Payload) -> PositionValuation | None:
    current, average = position.get("currentPrice"), position.get("averagePositionPrice")
    if position.get("instrumentType") not in {"share", "bond"} or not current or not average:
        return None
    price, cost = Money.parse(current), Money.parse(average)
    if price.currency != cost.currency:
        return None
    return share_valuation(quotation(position["quantity"]), price, cost)


def valuation_text(position: Payload) -> list[Text]:
    names = {
        "averagePositionPrice": "Средняя цена",
        "averagePositionPriceFifo": "Средняя цена FIFO",
        "currentPrice": "Текущая цена за шт.",
        "currentNkd": "НКД за шт.",
    }
    quantity = compact_number(quotation(position["quantity"]))
    lines = [field("Количество", f"{quantity} шт.")]
    for name, label in names.items():
        if position.get(name):
            lines.append(field(label, Money.parse(position[name]).format()))
    valuation = position_valuation(position)
    if valuation is not None:
        qualifier = " без НКД" if position.get("instrumentType") == "bond" else ""
        lines.append(field(f"Стоимость позиции{qualifier}", valuation.market.format()))
        if valuation.return_percent is not None:
            lines.append(field("Доходность без выплат и НКД", f"{valuation.return_percent:+.2f}%"))
    return lines


def card(
    data: Payload,
    positions: list[tuple[str, Payload]],
    quote: Payload | None,
    tz: ZoneInfo,
    *,
    expanded: bool = False,
    snapshot_at: str | None = None,
    details_unavailable: bool = False,
) -> Text:
    uid = data.get("uid")
    title = instrument_label(data)
    lines: list[str | Text] = [Bold(title)]
    if data.get("instrumentType") != "bond" and data.get("name") and data["name"] != title:
        lines.append(Italic(data["name"]))
    owned = [(name, p) for name, p in positions if uid and p.get("instrumentUid") == uid]
    lines += ["", Bold("Цена и параметры")]
    if quote and quote.get("price") and quote.get("time"):
        price = compact_number(quotation(quote["price"]))
        unit = (
            "%" if data.get("instrumentType") == "bond" else str(data.get("currency", "")).upper()
        )
        lines += [
            field("Последняя сделка", f"{price} {unit}".rstrip()),
            Italic(local_time(quote["time"], tz)),
        ]
    else:
        prices = {Money.parse(p["currentPrice"]) for _, p in owned if p.get("currentPrice")}
        if snapshot_at and len(prices) == 1:
            lines += [
                field("Цена по снимку за шт.", next(iter(prices)).format()),
                Italic(local_time(snapshot_at, tz)),
            ]
        else:
            lines.append("Последняя рыночная котировка недоступна.")
    if data.get("maturityDate"):
        maturity = timestamp(data["maturityDate"]).date()
        lines.append(field("Погашение", f"{maturity:%d.%m.%Y}"))

    if owned:
        quantity = compact_number(sum((quotation(p["quantity"]) for _, p in owned), ZERO))
        lines += ["", Bold("Моя позиция"), field("Количество", f"{quantity} шт.")]
        results = [position_valuation(p) for _, p in owned]
        if all(result is not None for result in results):
            aggregate = format_totals(
                total_by_currency(r.unrealized for r in results if r is not None)
            )
            lines += [field("Открытый результат", aggregate), Italic("Без выплат и НКД")]
        daily_values = [daily_money(p) for _, p in owned]
        if all(value is not None for value in daily_values):
            by_currency = total_by_currency(value for value in daily_values if value is not None)
            values = " · ".join(
                format_change(Money(amount, code)) for code, amount in sorted(by_currency.items())
            )
            lines.append(field("За день по данным брокера", values))
    else:
        lines += ["", "Открытой позиции на выбранных счетах нет."]

    if expanded:
        lines += ["", Bold("Реквизиты бумаги")]
        if details_unavailable:
            lines.append(Italic("Часть реквизитов пока недоступна."))
        for key, label in {
            "ticker": "Тикер",
            "isin": "ISIN",
            "figi": "FIGI",
            "sector": "Отрасль",
            "exchange": "Площадка",
            "lot": "Лот",
            "currency": "Валюта",
        }.items():
            value = data.get(key)
            if value and (key != "ticker" or value != data.get("isin")):
                shown = str(value).upper() if key == "currency" else str(value)
                lines.append(field(label, shown))
        if data.get("nominal"):
            lines.append(field("Номинал", Money.parse(data["nominal"]).format()))
        for name, position in owned:
            lines += ["", Bold(f"Счёт · {name}"), *valuation_text(position)]
    return as_list(*lines)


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
