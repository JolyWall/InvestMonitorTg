import csv
from collections.abc import Sequence
from decimal import Decimal
from io import BytesIO, StringIO

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from openpyxl import Workbook

from .domain import Payload, quotation
from .views import position_label, totals

Cell = str | Decimal


def safe_cell(value: str) -> str:
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def sheets(
    at: str,
    portfolios: Payload,
    ledger: list[tuple[str, Payload]],
    history: Sequence[tuple[str, Payload]],
) -> dict[str, list[list[Cell]]]:
    positions: list[list[Cell]] = [["Счёт", "Инструмент", "UID", "Тип", "Количество, шт."]]
    operations: list[list[Cell]] = [["Счёт", "Дата", "Тип", "Инструмент", "Сумма", "Валюта"]]
    snapshots: list[list[Cell]] = [["Дата", "Капитал", "Валюта"]]
    for key, account in portfolios.items():
        for position in account["positions"]:
            positions.append(
                [
                    key,
                    position_label(position),
                    position.get("instrumentUid", ""),
                    position.get("instrumentType", ""),
                    quotation(position["quantity"]),
                ]
            )
    for key, operation in ledger:
        payment = operation.get("payment")
        operations.append(
            [
                key,
                operation["date"],
                operation.get("type", ""),
                operation.get("instrumentUid", ""),
                quotation(payment) if payment else "",
                payment.get("currency", "") if payment else "",
            ]
        )
    for date, data in history:
        if portfolios and portfolios.keys() <= data.keys():
            snapshots.extend(
                [date, amount, code]
                for code, amount in totals({key: data[key] for key in portfolios}).items()
            )
    overview: list[list[Cell]] = [["Дата снимка", "Капитал", "Валюта"]]
    overview.extend([at, amount, code] for code, amount in totals(portfolios).items())
    return {
        "Сводка": overview,
        "Портфель": positions,
        "Операции": operations,
        "История стоимости": snapshots,
    }


def csv_bytes(rows: list[list[Cell]]) -> bytes:
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerows(
        [safe_cell(cell) if isinstance(cell, str) else format(cell, "f") for cell in row]
        for row in rows
    )
    return output.getvalue().encode("utf-8-sig")


def xlsx_bytes(data: dict[str, list[list[Cell]]]) -> bytes:
    book = Workbook(write_only=True)
    for title, rows in data.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(
                [
                    safe_cell(cell)
                    if isinstance(cell, str)
                    else (
                        cell if len(cell.normalize().as_tuple().digits) <= 15 else format(cell, "f")
                    )
                    for cell in row
                ]
            )
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def chart_bytes(x: Sequence, y: Sequence, label: str) -> bytes:
    figure = Figure(figsize=(8, 4), layout="constrained")
    axis = figure.subplots()
    axis.plot(x, y, color="#176556")
    axis.set_ylabel(label)
    axis.grid(alpha=0.25)
    figure.autofmt_xdate()
    output = BytesIO()
    FigureCanvasAgg(figure).print_png(output)
    return output.getvalue()
