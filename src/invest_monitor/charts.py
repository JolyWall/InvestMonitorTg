from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from math import ceil, log10
from textwrap import shorten

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import AutoDateLocator, DateFormatter, date2num
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter, MaxNLocator

BACKGROUND = "#101b2d"
SURFACE = "#17263c"
TEXT = "#f3f6fc"
MUTED = "#b4c3d8"
GRID = "#36465f"


def number(value: Decimal | float, precision: int = 2) -> str:
    return f"{value:,.{precision}f}".replace(",", " ").replace(".", ",").replace("-", "−")


def chart_bytes(
    dates: Sequence[datetime],
    values: Sequence[Decimal],
    title: str,
    unit: str,
    *,
    series: str,
) -> bytes:
    first, last = values[0], values[-1]
    ascending = last >= first
    accent = "#56e0bf" if ascending else "#ff9b94"
    figure = Figure(figsize=(8, 5.2), dpi=144, facecolor=BACKGROUND)
    axis = figure.add_axes((0.16, 0.18, 0.79, 0.46), facecolor=SURFACE)
    x = date2num(dates)
    float_values = [float(value) for value in values]
    lowest, highest = min(float_values), max(float_values)
    margin = (highest - lowest) * 0.16 if lowest != highest else max(abs(highest) * 0.005, 0.001)
    floor = lowest - margin

    figure.text(
        0.055,
        0.91,
        shorten(title, width=42, placeholder="…"),
        color=TEXT,
        fontsize=22,
        fontweight="bold",
    )
    date_range = dates[0].strftime("%d.%m.%Y")
    if dates[-1].date() != dates[0].date():
        date_range += " — " + dates[-1].strftime("%d.%m.%Y")
    figure.text(0.055, 0.835, f"{series}  ·  {date_range}", color=MUTED, fontsize=12)
    value_text = number(last) + (f" {unit}" if unit else "")
    figure.text(0.055, 0.725, value_text, color=TEXT, fontsize=26, fontweight="bold")
    if len(values) > 1 and first > 0:
        change = (last / first - 1) * 100
        delta = (("+" if change > 0 else "") + number(change) + "%").replace("+0,00%", "0,00%")
        figure.text(0.945, 0.754, delta, ha="right", color=accent, fontsize=16, fontweight="bold")
        figure.text(0.945, 0.712, "Изменение за период", ha="right", color=MUTED, fontsize=10)

    axis.set_ylim(floor, highest + margin)
    axis.margins(x=0.07)
    axis.plot(x, float_values, color=accent, linewidth=2.5, solid_capstyle="round", zorder=3)
    if len(values) > 1:
        axis.fill_between(x, float_values, floor, color=accent, alpha=0.13, zorder=2)
    axis.scatter(
        x[-1], float_values[-1], s=85, color=accent, edgecolor=SURFACE, linewidth=1.6, zorder=4
    )
    timezone = dates[0].tzinfo
    axis.xaxis.set_major_locator(AutoDateLocator(tz=timezone, minticks=3, maxticks=5))
    intraday = dates[-1] - dates[0] <= timedelta(days=1)
    axis.xaxis.set_major_formatter(DateFormatter("%H:%M" if intraday else "%d.%m", tz=timezone))
    if len(dates) == 1:
        axis.set_xlim(x[0] - 0.015, x[0] + 0.015)
        axis.set_xticks([x[0]])
    axis.yaxis.set_major_locator(MaxNLocator(nbins=4, prune="both"))
    precision = max(0, min(8, ceil(-log10((highest - lowest + 2 * margin) / 4))))
    axis.yaxis.set_major_formatter(FuncFormatter(lambda value, _: number(value, precision)))
    axis.tick_params(axis="both", colors=MUTED, labelsize=13, length=0, pad=9)
    axis.grid(axis="y", color=GRID, linewidth=0.8, zorder=1)
    for spine in axis.spines.values():
        spine.set_visible(False)

    output = BytesIO()
    FigureCanvasAgg(figure).print_png(output)
    return output.getvalue()
