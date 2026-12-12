import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    TelegramObject,
)

from .broker import INSTRUMENTS, MARKET, Broker, BrokerError
from .config import Settings
from .delivery import state_counts
from .domain import ZERO, Money, Payload, quotation, timestamp
from .exports import chart_bytes, csv_bytes, sheets, xlsx_bytes
from .notify import clear_alerts, get_alerts, save_alert
from .performance import PeriodResult, investment_result
from .store import Store
from .sync import Synchronizer
from .views import (
    card,
    change_text,
    history_points,
    instrument_label,
    local_time,
    payment_summary,
    position_items,
    position_label,
    scope_for,
    select_portfolios,
    summary,
    totals,
)

LOG = logging.getLogger(__name__)
MENU = [
    [("📊 Портфель", "portfolio"), ("📈 Динамика", "history")],
    [("Акции", "stocks:0"), ("Облигации", "bonds:0")],
    [("Дивиденды", "dividends"), ("Купоны", "coupons")],
    [("Календарь", "calendar"), ("Аналитика", "analytics")],
    [("Уведомления", "alerts"), ("Отчёты", "reports")],
    [("Поиск бумаги", "search"), ("Настройки", "settings")],
]


Buttons = list[list[tuple[str, str]]]


@dataclass(frozen=True)
class ChartPage:
    text: str
    rows: Buttons
    image: bytes


async def show_page(
    message: Message, page: tuple[str, Buttons] | ChartPage, route: str, *, editing: bool
) -> None:
    text, rows = (page.text, page.rows) if isinstance(page, ChartPage) else page
    markup = keyboard(rows if route == "menu" else [*rows, [("Главное меню", "menu")]])
    if isinstance(page, ChartPage):
        photo = BufferedInputFile(page.image, filename="chart.png")
        caption = text[:900]
        if editing:
            await message.edit_media(
                InputMediaPhoto(media=photo, caption=caption), reply_markup=markup
            )
        else:
            await message.answer_photo(photo, caption=caption, reply_markup=markup)
    elif editing and message.photo:
        # Telegram cannot turn a photo into a plain text message.
        await message.answer(intact(text), reply_markup=markup)
        try:
            await message.delete()
        except TelegramBadRequest:
            LOG.warning("Telegram не разрешил удалить сообщение с графиком")
            await message.edit_reply_markup()
    elif editing:
        await message.edit_text(intact(text), reply_markup=markup)
    else:
        await message.answer(intact(text), reply_markup=markup)


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text[:60], callback_data=route) for text, route in row]
            for row in rows
        ]
    )


def intact(text: str) -> str:
    return text if len(text) <= 3900 else text[:3850] + "\n… Список сокращён."


class PrivateAccess(BaseMiddleware):
    def __init__(self, users: set[int]) -> None:
        self.users = users

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message):
            message, user = event, event.from_user
        elif isinstance(event, CallbackQuery) and isinstance(event.message, Message):
            message, user = event.message, event.from_user
        else:
            return None
        if not user or user.id not in self.users or message.chat.type != "private":
            return None
        try:
            return await handler(event, data)
        except Exception as error:  # noqa: BLE001
            LOG.warning("Обработка запроса прервана (%s)", type(error).__name__)
            await message.answer(
                str(error)
                if isinstance(error, BrokerError)
                else "Данные временно недоступны. Попробуйте позже."
            )
            return None


class MonitorBot:
    def __init__(
        self, store: Store, broker: Broker, sync: Synchronizer, settings: Settings
    ) -> None:
        self.store = store
        self.broker = broker
        self.sync = sync
        self.settings = settings
        self.tz = ZoneInfo(settings.app_timezone)

    async def current(self, user_id: int) -> tuple[str, Payload, set[str]]:
        current = await self.store.latest()
        if not current:
            raise BrokerError("Снимков пока нет. Попробуйте обновить данные.")
        at, data = current
        selected = await self.store.scope(user_id)
        scope = scope_for(
            data, selected if selected is not None else self.settings.default_account_ids or None
        )
        return at, select_portfolios(data, scope), scope

    async def search(self, query: str) -> tuple[str, list[list[tuple[str, str]]]]:
        if not 2 <= len(query) <= 100:
            return "Отправьте тикер, ISIN или название длиной от 2 до 100 символов.", []
        response = await self.broker.read(INSTRUMENTS, "FindInstrument", {"query": query})
        rows = [
            [
                (
                    " · ".join(
                        dict.fromkeys(
                            filter(
                                None,
                                (
                                    instrument_label(item),
                                    item.get("name"),
                                    item.get("ticker"),
                                    item.get("classCode"),
                                ),
                            )
                        )
                    ),
                    "card:" + item["uid"],
                )
            ]
            for item in response.get("instruments", [])[:20]
            if item.get("uid") and len(item["uid"].encode()) <= 58
        ]
        return ("Выберите инструмент." if rows else "Инструмент не найден."), rows

    async def security(
        self,
        uid: str,
        portfolios: Payload,
        *,
        expanded: bool = False,
        opening_portfolios: Payload | None = None,
    ) -> tuple[str, Buttons]:
        request = {"idType": "INSTRUMENT_ID_TYPE_UID", "id": uid}
        item = (await self.broker.read(INSTRUMENTS, "GetInstrumentBy", request))["instrument"]
        kind = item.get("instrumentType")
        if kind in {"share", "bond"}:
            details = (
                await self.broker.read(
                    INSTRUMENTS, "BondBy" if kind == "bond" else "ShareBy", request
                )
            )["instrument"]
            item = {**item, **details}
        response = await self.broker.read(MARKET, "GetLastPrices", {"instrumentId": [uid]})
        quote = next(
            (q for q in response.get("lastPrices", []) if q.get("instrumentUid") == uid), None
        )
        text = card(
            item,
            position_items(portfolios),
            quote,
            self.tz,
            expanded=expanded,
            opening_positions=position_items(opening_portfolios) if opening_portfolios else None,
        )
        return text, [
            [
                ("Кратко", "card:" + uid) if expanded else ("Подробнее", "info:" + uid),
                ("График цен", "chart:" + uid),
            ],
            [("Назад", "bonds:0" if kind == "bond" else "stocks:0")],
        ]

    async def calendar(self, portfolios: Payload) -> str:
        now = datetime.now(UTC)
        requests = {}
        for _, position in position_items(portfolios):
            figi, kind = position.get("figi"), position.get("instrumentType")
            if figi and kind in {"share", "bond"}:
                requests[figi] = (kind, position_label(position))
        events: list[tuple[datetime, str]] = []
        unavailable = 0
        for figi, (kind, label) in list(requests.items())[:25]:
            bond = kind == "bond"
            try:
                response = await self.broker.read(
                    INSTRUMENTS,
                    "GetBondCoupons" if bond else "GetDividends",
                    {
                        "figi": figi,
                        "from": now.isoformat(),
                        "to": (now + timedelta(days=90)).isoformat(),
                    },
                )
            except BrokerError:
                unavailable += 1
                continue
            for item in response.get("events" if bond else "dividends", []):
                date = item.get("couponDate" if bond else "recordDate")
                value = item.get("payOneBond" if bond else "dividendNet")
                if date and value and timestamp(date) >= now:
                    kind_label = "купон" if bond else "реестр дивидендов"
                    events.append(
                        (timestamp(date), f"• {label} · {kind_label} {Money.parse(value).format()}")
                    )
        lines = ["Календарь на 90 дней", "Суммы за одну бумагу"]
        previous_date = None
        for event_at, label in sorted(events)[:35]:
            day = event_at.astimezone(self.tz).date()
            if day != previous_date:
                lines += ["", day.strftime("%d.%m.%Y")]
                previous_date = day
            lines.append(label)
        if not events:
            lines += ["", "События не получены."]
        if len(events) > 35:
            lines += ["", f"Показано 35 из {len(events)} событий."]
        lines += ["", f"Проверено бумаг · {min(len(requests), 25)} из {len(requests)}"]
        if unavailable:
            lines.append(f"Ошибок загрузки · {unavailable}")
        return "\n".join(lines)

    async def day_opening(self, at: str, scope: set[str]) -> tuple[str, Payload] | None:
        today = datetime.now(self.tz).date()
        midnight = datetime.combine(today, time.min, tzinfo=self.tz).astimezone(UTC)
        if not scope or timestamp(at) < midnight:
            return None
        baseline = await self.store.snapshot_before(midnight.isoformat())
        if baseline is None:
            return None
        start, opening_portfolios = baseline
        if (
            midnight - timestamp(start) > timedelta(hours=1)
            or not scope <= opening_portfolios.keys()
        ):
            return None
        return start, select_portfolios(opening_portfolios, scope)

    async def results(self, at: str, portfolios: Payload, scope: set[str]) -> str:
        if not scope:
            return ""
        # One consistent upper bound for both periods, even if a sync completes mid-render.
        ledger = await self.store.operations_through(scope, at)
        closing = totals(portfolios)["RUB"]
        funded = frozenset(
            account for account, row in portfolios.items() if totals({account: row})["RUB"]
        )
        lifetime = investment_result(
            ZERO, closing, ((account, op) for account, _, op in ledger), funded_accounts=funded
        )

        daily = PeriodResult(None, "нет свежих снимков для сравнения")
        baseline = await self.day_opening(at, scope)
        if baseline:
            start, opening_portfolios = baseline
            daily = investment_result(
                totals(opening_portfolios)["RUB"],
                closing,
                ((account, op) for account, date, op in ledger if date > start),
            )

        return (
            "Финансовый результат · оценка по операциям\n"
            f"За день · {daily.format()}\n"
            f"За всё время · {lifetime.format()}"
        )

    async def render(
        self, route: str, user: int, message: Message
    ) -> tuple[str, Buttons] | ChartPage:
        if route == "menu":
            return "Invest Monitor", MENU
        if route == "help":
            return (
                "Управляйте ботом через кнопки. Отправьте тикер или ISIN для поиска.\n"
                "/position ТИКЕР · карточка\n"
                "/alert UID above 100.50 · одно уведомление при достижении цены\n"
                "Для нижнего порога укажите below. Для облигаций порог в процентах."
                "\n/clearalerts · отключить все свои правила"
            ), []
        if route == "status":
            latest = await self.store.latest()
            date = local_time(latest[0], self.tz) if latest else "снимков нет"
            return f"Последняя синхронизация: {date}\nОчередь: {await state_counts(self.store)}", []
        if route == "search":
            return "Отправьте тикер, ISIN или название эмитента.", []
        if route == "refresh":
            await self.sync.refresh()
            route = "portfolio"
        if route == "reports":
            return "Отчёты по снимкам брокера", [
                [("День", "today"), ("Неделя", "week"), ("Месяц", "month"), ("Год", "year")],
                [("CSV", "csv"), ("XLSX", "xlsx")],
            ]
        if route == "alerts":
            rules = await get_alerts(self.store, {user})
            return "\n".join(
                [
                    "Активные ценовые пороги",
                    *(f"{r.uid} · {r.direction} · {r.threshold}" for r in rules),
                    *([] if rules else ["Правил нет."]),
                    "Команды настройки доступны в /help.",
                ]
            ), []
        if route.startswith(("card:", "info:")):
            opening = None
            try:
                at, positions, scope = await self.current(user)
                opening = await self.day_opening(at, scope)
            except BrokerError:
                positions = {}
            return await self.security(
                route[5:],
                positions,
                expanded=route.startswith("info:"),
                opening_portfolios=opening[1] if opening else None,
            )
        if route.startswith("chart:"):
            return await self.price_chart(route[6:])
        at, portfolios, scope = await self.current(user)
        if route in {"portfolio", "analytics", "today"}:
            overview = summary(at, portfolios, self.tz)
            results = await self.results(at, portfolios, scope)
            title = {"portfolio": "", "analytics": "Аналитика", "today": "Отчёт за день"}[route]
            text = "\n\n".join(filter(None, (title, results, overview)))
            return text, [[("Обновить", "refresh")]] if route == "portfolio" else []
        if route.startswith(("stocks:", "bonds:")):
            name, number = route.split(":", 1)
            kind = "share" if name == "stocks" else "bond"
            entries = {
                p["instrumentUid"]: position_label(p)
                for _, p in position_items(portfolios, kind)
                if p.get("instrumentUid") and len(p["instrumentUid"].encode()) <= 58
            }
            ordered = sorted(entries.items(), key=lambda entry: (entry[1].casefold(), entry[0]))
            page = min(int(number), max(0, (len(ordered) - 1) // 10))
            rows = [[(label, "card:" + uid)] for uid, label in ordered[page * 10 : page * 10 + 10]]
            arrows = []
            if page:
                arrows.append(("←", f"{name}:{page - 1}"))
            if len(ordered) > (page + 1) * 10:
                arrows.append(("→", f"{name}:{page + 1}"))
            label = "Акции" if kind == "share" else "Облигации"
            return f"{label} · {len(ordered)} инструментов", rows + ([arrows] if arrows else [])
        if route in {"dividends", "coupons"}:
            dividend = route == "dividends"
            ledger = await self.store.ledger(scope)
            value = payment_summary(ledger, "DIVIDEND" if dividend else "COUPON")
            return (
                f"{'Дивиденды' if dividend else 'Купоны'}\nПо последним 1000 операциям: {value}",
                [[("Будущие выплаты", "calendar")]],
            )
        if route == "calendar":
            return await self.calendar(portfolios), []
        if route == "settings" or route.startswith("scope:"):
            latest = await self.store.latest()
            available = latest[1] if latest else {}
            if route == "scope:all":
                await self.store.save_scope(user, set(available))
                scope = set(available)
            if route.startswith("scope:") and route != "scope:all":
                target = route[6:]
                if target not in available:
                    return "Счёт недоступен. Откройте настройки заново.", [
                        [("Настройки", "settings")]
                    ]
                changed = scope ^ {target}
                if not changed:
                    return "Выберите хотя бы один счёт.", [[("Настройки", "settings")]]
                await self.store.save_scope(user, changed)
                scope = changed
            return "Счета для сводки · нажмите для изменения выбора", [
                [
                    (
                        ("✓ " if key in scope else "○ ") + (row["account"].get("name") or key),
                        "scope:" + key,
                    )
                ]
                for key, row in available.items()
                if len(key.encode()) <= 58
            ] + [[("Включить все текущие счета", "scope:all")]]
        days = {"week": 7, "month": 30, "year": 365}.get(route, 90)
        history = await self.store.history(
            (datetime.now(UTC) - timedelta(days=days)).isoformat(), at
        )
        if route in {"week", "month", "year", "history"}:
            points = history_points(history, scope)
            text = f"Последние {days} дн. · {len(points)} снимков\n{change_text(points)}"
            if route == "history":
                results = await self.results(at, portfolios, scope)
                if results:
                    text = f"{results}\n\n{text}"
                if points:
                    image = await asyncio.to_thread(
                        chart_bytes, [p[0] for p in points], [p[1] for p in points], "Капитал, RUB"
                    )
                    return ChartPage(text, [], image)
            return text, []
        if route in {"csv", "xlsx"}:
            tables = sheets(at, portfolios, await self.store.ledger(scope), history)
            if route == "xlsx":
                content = await asyncio.to_thread(xlsx_bytes, tables)
                await message.answer_document(BufferedInputFile(content, filename="portfolio.xlsx"))
            else:
                for index, sheet_rows in enumerate(tables.values(), 1):
                    await message.answer_document(
                        BufferedInputFile(csv_bytes(sheet_rows), filename=f"portfolio-{index}.csv")
                    )
            return "Экспорт включает последние 1000 операций и снимки за 90 дней.", []
        return "Выберите раздел.", MENU

    async def price_chart(self, uid: str) -> tuple[str, Buttons] | ChartPage:
        end = datetime.now(UTC)
        response = await self.broker.read(
            MARKET,
            "GetCandles",
            {
                "instrumentId": uid,
                "from": (end - timedelta(days=90)).isoformat(),
                "to": end.isoformat(),
                "interval": "CANDLE_INTERVAL_DAY",
            },
        )
        candles = sorted(
            (
                c
                for c in response.get("candles", [])
                if c.get("isComplete") and c.get("close") and c.get("time")
            ),
            key=lambda c: c["time"],
        )
        rows = [[("Карточка", "card:" + uid)]]
        if not candles:
            return "Завершённых свечей за период нет.", rows

        image = await asyncio.to_thread(
            chart_bytes,
            [timestamp(c["time"]) for c in candles],
            [quotation(c["close"]) for c in candles],
            "Цена в единицах котировки",
        )
        return ChartPage("График цены · дневные свечи за 90 дней", rows, image)

    def router(self) -> Router:
        router = Router()
        access = PrivateAccess(self.settings.allowed_telegram_user_ids)
        router.message.outer_middleware(access)
        router.callback_query.outer_middleware(access)
        commands = [
            "start",
            "menu",
            "portfolio",
            "stocks",
            "bonds",
            "position",
            "today",
            "week",
            "month",
            "year",
            "history",
            "analytics",
            "dividends",
            "coupons",
            "calendar",
            "alerts",
            "reports",
            "settings",
            "status",
            "help",
            "alert",
            "clearalerts",
        ]

        @router.message(Command(*commands))
        async def command(message: Message) -> None:
            assert message.from_user and message.text
            parts = message.text.split(maxsplit=1)
            route = parts[0][1:].split("@", 1)[0]
            user = message.from_user.id
            if route == "alert":
                args = parts[1].split() if len(parts) == 2 else []
                try:
                    uid, direction, level = args
                    threshold = Decimal(level)
                    if (
                        direction not in {"above", "below"}
                        or not threshold.is_finite()
                        or not (0 < threshold <= Decimal(1000000000))
                        or len(uid) != 36
                        or len(level) > 24
                    ):
                        raise ValueError
                except (ValueError, InvalidOperation):
                    await message.answer("Формат: /alert UID above 100.50")
                    return
                item = await self.broker.read(
                    INSTRUMENTS,
                    "GetInstrumentBy",
                    {
                        "idType": "INSTRUMENT_ID_TYPE_UID",
                        "id": uid,
                    },
                )
                if item.get("instrument", {}).get("uid") != uid:
                    await message.answer("Инструмент не найден.")
                    return
                await save_alert(self.store, user, uid, direction, threshold)
                await message.answer("Одноразовый ценовой порог сохранён.")
                return
            if route == "clearalerts":
                await clear_alerts(self.store, user)
                await message.answer("Правила отключены.")
                return
            page: tuple[str, Buttons] | ChartPage
            if route == "position" and len(parts) > 1:
                page = await self.search(parts[1])
            else:
                route = {
                    "start": "menu",
                    "stocks": "stocks:0",
                    "bonds": "bonds:0",
                    "position": "search",
                }.get(route, route)
                page = await self.render(route, user, message)
            await show_page(message, page, route, editing=False)

        @router.callback_query(
            F.data.regexp(
                r"^(menu|portfolio|refresh|(?:stocks|bonds):[0-9]{1,6}|(?:card|info|chart|scope):"
                r"[A-Za-z0-9_-]{1,58}|dividends|coupons|calendar|history|analytics|search|"
                r"alerts|reports|today|week|month|year|csv|xlsx|settings)$"
            )
        )
        async def callback(query: CallbackQuery) -> None:
            assert isinstance(query.message, Message) and query.data
            await query.answer()
            page = await self.render(query.data, query.from_user.id, query.message)
            try:
                await show_page(query.message, page, query.data, editing=True)
            except TelegramBadRequest as error:
                if "message is not modified" not in error.message:
                    raise

        @router.message(F.text & ~F.text.startswith("/"))
        async def search_message(message: Message) -> None:
            text, rows = await self.search(message.text or "")
            await message.answer(text, reply_markup=keyboard(rows + [[("Главное меню", "menu")]]))

        return router
