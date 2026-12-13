import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from time import monotonic
from typing import Any, cast
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    TelegramObject,
)
from aiogram.utils.formatting import Bold, Italic, Text, as_list

from .broker import INSTRUMENTS, Broker, BrokerError
from .charts import chart_bytes
from .config import REPORT_TIME_PATTERN, ReportMode, Settings
from .delivery import state_counts
from .domain import Money, Payload, quotation, timestamp
from .exports import csv_bytes, sheets, xlsx_bytes
from .gemini import GeminiChat, portfolio_context
from .market_pages import MarketPages
from .notify import (
    AlertDirection,
    clear_alerts,
    get_alerts,
    parse_threshold,
    price_unit,
    remove_alert,
    save_alert,
)
from .performance import broker_performance, format_percent, read_percent
from .reports import DEFAULT_EXCHANGE, REPORT_MODE_LABELS, daily_overview, default_daily_report
from .store import DailyReportRule, Store
from .sync import Synchronizer
from .views import (
    card,
    change_text,
    compact_number,
    field,
    history_points,
    instrument_label,
    local_time,
    payment_summary,
    position_items,
    position_label,
    scope_for,
    select_portfolios,
    summary,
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
MessageText = str | Text
CALENDAR_PAGE_SIZE = 8
ALERT_PAGE_SIZE = 8
ALERT_DIRECTIONS: dict[str, AlertDirection] = {"a": "above", "b": "below"}
ALERT_UID = r"[A-Za-z0-9_-]{1,48}"


@dataclass(frozen=True)
class AlertInput:
    instrument: Payload
    direction: AlertDirection
    message_id: int
    expires_at: float


@dataclass(frozen=True)
class ChartPage:
    text: MessageText
    rows: Buttons
    image: bytes


Page = tuple[MessageText, Buttons] | ChartPage


def limited(text: MessageText, limit: int) -> Text:
    rich = text if isinstance(text, Text) else Text(text)
    if len(rich) <= limit:
        return rich
    suffix = "\n… Список сокращён."
    plain, _ = rich.render()
    prefix = plain.encode("utf-16-le")[: (limit - len(suffix)) * 2].decode(
        "utf-16-le", errors="ignore"
    )
    if "\n" in prefix:
        prefix = prefix.rsplit("\n", 1)[0]
    return Text(prefix, suffix)


async def show_page(message: Message, page: Page, route: str, *, editing: bool) -> None:
    text, rows = (page.text, page.rows) if isinstance(page, ChartPage) else page
    markup = keyboard(rows if route == "menu" else [*rows, [("Главное меню", "menu")]])
    if isinstance(page, ChartPage):
        photo = BufferedInputFile(page.image, filename="chart.png")
        caption = limited(text, 1000).as_caption_kwargs()
        if editing:
            await message.edit_media(InputMediaPhoto(media=photo, **caption), reply_markup=markup)
        else:
            await message.answer_photo(photo, **caption, reply_markup=markup)
    else:
        body = limited(text, 4000).as_kwargs()
        if editing and message.photo:
            # Telegram cannot turn a photo into a plain text message.
            await message.answer(**body, reply_markup=markup)
            try:
                await message.delete()
            except TelegramBadRequest:
                LOG.warning("Telegram не разрешил удалить сообщение с графиком")
                await message.edit_reply_markup()
        elif editing:
            await message.edit_text(**body, reply_markup=markup)
        else:
            await message.answer(**body, reply_markup=markup)


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text[:60], callback_data=route) for text, route in row]
            for row in rows
        ]
    )


class PrivateAccess(BaseMiddleware):
    def __init__(
        self,
        users: set[int],
        resolver: Callable[[int], "MonitorBot | None"] | None = None,
        *,
        invitations: bool = False,
    ) -> None:
        self.users = users
        self.resolver = resolver
        self.invitations = invitations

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
        if not user or message.chat.type != "private":
            return None
        profile = self.resolver(user.id) if self.resolver is not None else None
        if self.resolver is not None and profile is None:
            command = (message.text or "").split(maxsplit=1)
            if (
                self.invitations
                and isinstance(event, Message)
                and command
                and (command[0].split("@", 1)[0].casefold() == "/start")
            ):
                await message.answer(
                    f"Доступ по приглашению. Ваш Telegram ID: {user.id}. "
                    "После приглашения отправьте /connect."
                )
            elif self.invitations and isinstance(event, CallbackQuery):
                await event.answer("Подключите портфель через /connect.")
            return None
        if self.resolver is None and user.id not in self.users:
            return None
        task = asyncio.current_task()
        if profile is not None:
            data["profile"] = profile
            if task is not None:
                profile.handlers.add(task)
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
        finally:
            if profile is not None and task is not None:
                profile.handlers.discard(task)


class MonitorBot:
    def __init__(
        self, store: Store, broker: Broker, sync: Synchronizer, settings: Settings
    ) -> None:
        self.store = store
        self.broker = broker
        self.market = MarketPages(broker)
        self.ai_chats: dict[int, GeminiChat] = {}
        self.search_prompts: dict[int, int] = {}
        self.alert_inputs: dict[int, AlertInput] = {}
        self.handlers: set[asyncio.Task[Any]] = set()
        self.opening_pages: set[tuple[int, int]] = set()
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
        snapshot_at: str | None = None,
    ) -> tuple[Text, Buttons]:
        positions = position_items(portfolios)
        owned = [position for _, position in positions if position.get("instrumentUid") == uid]
        cached = next((p["instrument"] for p in owned if p.get("instrument")), None)
        item = cached or await self.market.instrument(uid)
        kind = item.get("instrumentType")
        quote = None
        details_unavailable = False
        has_snapshot_price = any(p.get("currentPrice") for p in owned)
        if expanded and kind in {"share", "bond"}:
            details, quote_result = await asyncio.gather(
                self.market.instrument(uid, kind), self.market.quote(uid), return_exceptions=True
            )
            if isinstance(details, BrokerError):
                details_unavailable = True
            elif isinstance(details, BaseException):
                raise details
            else:
                item = {**item, **details}
            if isinstance(quote_result, BrokerError):
                quote = None
            elif isinstance(quote_result, BaseException):
                raise quote_result
            else:
                quote = quote_result
        elif not has_snapshot_price:
            try:
                quote = await self.market.quote(uid)
            except BrokerError:
                pass

        text = card(
            item,
            positions,
            quote,
            self.tz,
            expanded=expanded,
            snapshot_at=snapshot_at,
            details_unavailable=details_unavailable,
        )
        return text, [
            [
                ("Кратко", "card:" + uid) if expanded else ("Подробнее", "info:" + uid),
                ("График цен", "chart:" + uid),
            ],
            *(
                [[("Оповещение о цене", "level:paper:" + uid)]]
                if re.fullmatch(ALERT_UID, uid)
                else []
            ),
            [("Назад", "bonds:0" if kind == "bond" else "stocks:0")],
        ]

    async def calendar(
        self, portfolios: Payload, filter_by: str, page: int
    ) -> tuple[Text, Buttons]:
        kind_filter = {"coupons": "bond", "dividends": "share"}.get(filter_by)
        title = {"coupons": "Будущие купоны", "dividends": "Реестры дивидендов"}.get(
            filter_by, "Календарь выплат"
        )
        today = datetime.now(self.tz).date()
        start = datetime.combine(today, time.min, tzinfo=self.tz).astimezone(UTC)
        requests = {}
        for _, position in position_items(portfolios, kind_filter):
            figi, kind = position.get("figi"), position.get("instrumentType")
            if figi and kind in {"share", "bond"}:
                requests[figi] = (kind, position_label(position))

        async def payments(figi: str, kind: str, label: str) -> list[tuple[datetime, str, str]]:
            events = await self.market.payment_events(figi, kind, start)
            kind_label = "купон" if kind == "bond" else "реестр"
            name = label if kind_filter else f"{label} · {kind_label}"
            return [(at, name, Money.parse(value).format()) for at, value in events if at >= start]

        tasks = [
            asyncio.create_task(payments(figi, kind, label))
            for figi, (kind, label) in list(requests.items())[:25]
        ]
        events: list[tuple[datetime, str, str]] = []
        unavailable = 0
        if tasks:
            try:
                done, pending = await asyncio.wait(tasks, timeout=12)
                unavailable += len(pending)
                for task in done:
                    try:
                        events.extend(task.result())
                    except BrokerError:
                        unavailable += 1
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        ordered = sorted(events)
        last_page = max(0, (len(ordered) - 1) // CALENDAR_PAGE_SIZE)
        page = min(page, last_page)
        lines: list[str | Text] = [Bold(title), Italic("Ближайшие 90 дней · суммы за одну бумагу")]
        previous_date = None
        for event_at, label, amount in ordered[
            page * CALENDAR_PAGE_SIZE : (page + 1) * CALENDAR_PAGE_SIZE
        ]:
            day = event_at.astimezone(self.tz).date()
            if day != previous_date:
                lines += ["", Bold(day.strftime("%d.%m.%Y"))]
                previous_date = day
            lines.append(Text("• ", field(label, amount)))
        if not events:
            lines += ["", "События не получены."]
        lines += ["", Italic(f"Загружено бумаг · {len(tasks) - unavailable} из {len(requests)}")]
        if unavailable:
            lines.append(Italic(f"Не ответили вовремя или возникла ошибка · {unavailable}"))
        arrows = []
        if page:
            arrows.append(("←", f"calendar:{filter_by}:{page - 1}"))
        if page < last_page:
            arrows.append(("→", f"calendar:{filter_by}:{page + 1}"))
        if last_page:
            lines.append(Italic(f"Страница {page + 1} из {last_page + 1}"))
        rows = [arrows] if arrows else []
        if unavailable:
            rows.append([("Повторить загрузку", f"calendar:{filter_by}:{page}")])
        return as_list(*lines), rows

    def results(self, portfolios: Payload) -> Text:
        if not portfolios:
            return Text()
        performance = broker_performance(portfolios)
        lines: list[str | Text] = [
            Bold("Доходность по данным Т‑Инвестиций"),
            field("За день", performance.daily_text()),
        ]
        if len(portfolios) == 1 and performance.current_percent is not None:
            lines.append(field("Текущая доходность", format_percent(performance.current_percent)))
        if len(portfolios) > 1:
            if performance.daily_amount is None:
                day_by_account = []
                for key, snapshot in portfolios.items():
                    result = broker_performance({key: snapshot})
                    if result.daily_amount is not None or result.daily_percent is not None:
                        name = snapshot["account"].get("name") or f"Счёт {key}"
                        day_by_account.append(field(name, result.daily_text()))
                if day_by_account:
                    lines += ["", Bold("За день по доступным счетам"), *day_by_account]
            accounts = []
            for key, snapshot in portfolios.items():
                percent = read_percent(snapshot["portfolio"], "expectedYield")
                if percent is not None:
                    name = snapshot["account"].get("name") or f"Счёт {key}"
                    accounts.append(field(name, format_percent(percent)))
            if accounts:
                lines += ["", Bold("Текущая доходность по счетам"), *accounts]
        lines.append(Italic("API не передаёт денежный итог за всё время."))
        return as_list(*lines)

    async def alert_instrument(self, uid: str) -> Payload:
        cached = await self.store.instruments({uid})
        item = cached[uid][1] if uid in cached else await self.market.instrument(uid)
        if item.get("uid") != uid:
            raise BrokerError("Инструмент не найден.")
        return item

    async def prompt_alert(
        self, message: Message, user: int, uid: str, direction: AlertDirection
    ) -> None:
        item = await self.alert_instrument(uid)
        name = instrument_label(item, uid)
        comparison = (
            "достигнет указанной цены или будет выше"
            if direction == "above"
            else ("достигнет указанной цены или будет ниже")
        )
        unit = price_unit(item) or "единицы котировки брокера"
        prompt = await message.answer(
            **as_list(
                Bold(name),
                f"Уведомление сработает один раз, когда цена {comparison}.",
                "",
                f"Ответьте на это сообщение числом. Единица котировки: {unit}.",
            ).as_kwargs(),
            reply_markup=ForceReply(input_field_placeholder="Например, 85,50", selective=False),
        )
        self.alert_inputs[user] = AlertInput(item, direction, prompt.message_id, monotonic() + 600)

    async def accept_alert_input(self, message: Message, user: int) -> bool:
        pending = self.alert_inputs.get(user)
        reply = message.reply_to_message
        if pending is None or reply is None or reply.message_id != pending.message_id:
            return False
        if pending.expires_at <= monotonic():
            self.alert_inputs.pop(user, None)
            await show_page(
                message,
                ("Время ввода истекло. Выберите бумагу заново.", [[("Ценовые пороги", "levels")]]),
                "levels",
                editing=False,
            )
            return True
        try:
            threshold = parse_threshold(message.text or "")
        except ValueError:
            prompt = await message.answer(
                "Введите положительную цену, например 85,50.",
                reply_markup=ForceReply(input_field_placeholder="Цена", selective=False),
            )
            self.alert_inputs[user] = AlertInput(
                pending.instrument, pending.direction, prompt.message_id, pending.expires_at
            )
            return True
        # Claim this prompt before the database call so simultaneous replies cannot overwrite it.
        self.alert_inputs.pop(user, None)
        item = pending.instrument
        uid = item["uid"]
        await save_alert(self.store, user, uid, pending.direction, threshold, instrument=item)
        condition = "от" if pending.direction == "above" else "до"
        threshold_text = f"{condition} {compact_number(threshold)} {price_unit(item)}".rstrip()
        body = as_list(Bold("Порог сохранён"), field(instrument_label(item, uid), threshold_text))
        rows = [[("Ценовые пороги", "levels")], [("Карточка", f"card:{uid}")]]
        await show_page(message, (body, rows), "levels", editing=False)
        return True

    async def price_alert_settings(self, route: str, user: int) -> Page:
        if route.startswith("level:pick:"):
            try:
                _, portfolios, _ = await self.current(user)
            except BrokerError:
                portfolios = {}
            items = {
                p["instrumentUid"]: position_label(p)
                for _, p in position_items(portfolios)
                if re.fullmatch(ALERT_UID, p.get("instrumentUid") or "")
                and p.get("instrumentType") != "currency"
            }
            papers = sorted(items.items(), key=lambda pair: pair[1].casefold())
            page = min(int(route.rsplit(":", 1)[1]), max(0, (len(papers) - 1) // ALERT_PAGE_SIZE))
            rows = [
                [(name, f"level:paper:{uid}")]
                for uid, name in papers[page * ALERT_PAGE_SIZE : (page + 1) * ALERT_PAGE_SIZE]
            ]
            arrows = []
            if page:
                arrows.append(("←", f"level:pick:{page - 1}"))
            if len(papers) > (page + 1) * ALERT_PAGE_SIZE:
                arrows.append(("→", f"level:pick:{page + 1}"))
            if arrows:
                rows.append(arrows)
            rows.extend([[("Найти другую бумагу", "search")], [("Назад", "levels")]])
            description = (
                "Выберите бумагу из портфеля или воспользуйтесь поиском."
                if papers
                else "Бумаги из портфеля пока недоступны. Можно воспользоваться поиском."
            )
            return as_list(Bold("Выберите бумагу"), description), rows
        if route.startswith("level:paper:"):
            uid = route.rsplit(":", 1)[1]
            item = await self.alert_instrument(uid)
            title = instrument_label(item, uid)
            unit = price_unit(item) or "единицы котировки брокера"
            return as_list(
                Bold(title),
                "",
                Bold("Оповещение о цене"),
                "Выберите условие срабатывания.",
                field("Единица котировки", unit),
            ), [
                [("Цена от… ↑", f"level:set:a:{uid}"), ("Цена до… ↓", f"level:set:b:{uid}")],
                [("Ценовые пороги", "levels"), ("Карточка", f"card:{uid}")],
            ]
        if route.startswith("level:drop:"):
            _, _, side, uid = route.split(":")
            await remove_alert(self.store, user, uid, ALERT_DIRECTIONS[side])
            route = "levels"

        rules = await get_alerts(self.store, {user})
        instruments = await self.store.instruments({rule.uid for rule in rules}) if rules else {}
        numbered = [
            (instrument_label(instruments.get(rule.uid, ("", {}))[1], rule.uid), rule)
            for rule in rules
        ]
        ordered = sorted(numbered, key=lambda pair: (pair[0].casefold(), pair[1].direction))
        number = int(route.split(":", 1)[1]) if route.startswith("levels:") else 0
        page = min(number, max(0, (len(ordered) - 1) // ALERT_PAGE_SIZE))
        lines: list[str | Text] = [
            Bold("Ценовые пороги"),
            Italic("Одно уведомление на каждый порог"),
        ]
        rows = []
        for name, rule in ordered[page * ALERT_PAGE_SIZE : (page + 1) * ALERT_PAGE_SIZE]:
            side = "a" if rule.direction == "above" else "b"
            condition = "от" if side == "a" else "до"
            threshold = compact_number(Decimal(rule.threshold))
            unit = price_unit(instruments.get(rule.uid, ("", {}))[1])
            lines.append(field(name, f"{condition} {threshold} {unit}".rstrip()))
            if re.fullmatch(ALERT_UID, rule.uid):
                rows.append(
                    [
                        (
                            f"Убрать · {condition} {threshold} · {name}",
                            f"level:drop:{side}:{rule.uid}",
                        )
                    ]
                )
        if not ordered:
            lines += ["", "Активных порогов пока нет."]
        arrows = []
        if page:
            arrows.append(("←", f"levels:{page - 1}"))
        if len(ordered) > (page + 1) * ALERT_PAGE_SIZE:
            arrows.append(("→", f"levels:{page + 1}"))
        if arrows:
            rows.append(arrows)
        rows.extend([[("Добавить порог", "level:pick:0")], [("Назад", "alerts")]])
        return as_list(*lines), rows

    async def daily_rule(self, user: int) -> DailyReportRule:
        saved = await self.store.daily_reports({user})
        return saved.get(user, default_daily_report(self.settings))

    def daily_label(self, rule: DailyReportRule) -> str:
        title = REPORT_MODE_LABELS[rule.mode]
        if rule.mode == "fixed":
            return f"{rule.local_time} · {self.tz.key}"
        if rule.mode == "off":
            return title
        return f"{title} · задержка {self.settings.report_delay_minutes} мин."

    async def daily_settings(self, route: str, user: int) -> Page:
        rule = await self.daily_rule(user)
        if route == "daily:preview":
            at, portfolios, scope = await self.current(user)
            if not scope:
                return "В выбранной группе нет доступных счетов.", [[("Назад", "daily")]]
            preview = daily_overview(
                at, portfolios, self.tz, hide_amounts=self.settings.hide_report_amounts
            )
            return as_list(Bold("Пример ежедневной сводки"), "", preview), [[("Назад", "daily")]]
        if route == "daily:times":
            times = sorted({rule.local_time, "19:15", "20:00", "21:00", "22:00", "23:55"})
            buttons = [(value, "daily:time:" + value.replace(":", "")) for value in times]
            rows = [buttons[index : index + 3] for index in range(0, len(buttons), 3)]
            text = as_list(
                Bold("Время сводки"),
                field("Часовой пояс", self.tz.key),
                "",
                "Выберите время. Для любого другого времени отправьте команду /reporttime 20:30.",
            )
            return text, [*rows, [("Назад", "daily")]]

        if route.startswith("daily:time:"):
            value = route.rsplit(":", 1)[1]
            local_time = f"{value[:2]}:{value[2:]}"
            if not re.fullmatch(REPORT_TIME_PATTERN, local_time):
                return "Некорректное время.", [[("Назад", "daily:times")]]
            await self.store.save_daily_report(user, "fixed", local_time)
            rule = DailyReportRule("fixed", local_time)
        elif route.startswith("daily:mode:"):
            selected = route.rsplit(":", 1)[1]
            if selected in {"off", "main", "evening", "both"}:
                mode = cast(ReportMode, selected)
                await self.store.save_daily_report(user, mode, rule.local_time)
                rule = DailyReportRule(mode, rule.local_time)

        text = as_list(
            Bold("Ежедневная сводка"),
            field("Отправка", self.daily_label(rule)),
            field("Биржа", self.settings.report_exchange or DEFAULT_EXCHANGE),
            "",
            "В торговые дни бот присылает итог по выбранным счетам и результат по бумагам.",
        )
        return text, [
            [("После основной сессии", "daily:mode:main")],
            [("После вечерней", "daily:mode:evening"), ("После обеих", "daily:mode:both")],
            [("В своё время", "daily:times"), ("Выключить", "daily:mode:off")],
            [("Пример сводки", "daily:preview")],
            [("Назад", "alerts")],
        ]

    async def render(self, route: str, user: int, message: Message) -> Page:
        if route == "menu":
            return Bold("Invest Monitor"), MENU
        if route == "help":
            return (
                "Управляйте ботом через кнопки. Отправьте тикер или ISIN для поиска.\n"
                "/position ТИКЕР · карточка\n"
                "Для оповещений о цене откройте «Уведомления» → «Ценовые пороги»."
                "\n/clearalerts · отключить все ценовые пороги"
                + (
                    "\n/ai · включить или выключить чат с Gemini"
                    if self.settings.gemini_api_key is not None
                    else ""
                )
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
            rule = await self.daily_rule(user)
            rules = await get_alerts(self.store, {user})
            return as_list(
                Bold("Уведомления"),
                "",
                field("Ежедневная сводка", self.daily_label(rule)),
                field("Ценовые пороги", f"активных правил · {len(rules)}"),
            ), [[("Ежедневная сводка", "daily")], [("Ценовые пороги", "levels")]]
        if route == "levels" or route.startswith(("levels:", "level:")):
            return await self.price_alert_settings(route, user)
        if route == "daily" or route.startswith("daily:"):
            return await self.daily_settings(route, user)
        if route.startswith(("card:", "info:", "chart:")):
            at = None
            try:
                at, positions, _ = await self.current(user)
            except BrokerError:
                positions = {}
            if route.startswith("chart:"):
                return await self.price_chart(route[6:], positions)
            return await self.security(
                route[5:],
                positions,
                expanded=route.startswith("info:"),
                snapshot_at=at,
            )
        at, portfolios, scope = await self.current(user)
        if route in {"portfolio", "analytics", "today"}:
            results = self.results(portfolios)
            title = {"portfolio": "Портфель", "analytics": "Аналитика", "today": "Отчёт за день"}[
                route
            ]
            text = summary(at, portfolios, self.tz, title, results)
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
            caption = as_list(Bold(label), Italic(f"Инструментов · {len(ordered)}"))
            return caption, rows + ([arrows] if arrows else [])
        if route in {"dividends", "coupons"}:
            dividend = route == "dividends"
            ledger = await self.store.ledger(scope)
            value = payment_summary(ledger, "DIVIDEND" if dividend else "COUPON")
            return (
                as_list(
                    Bold("Дивиденды" if dividend else "Купоны"),
                    "",
                    field("Получено", value),
                    Italic("По последним 1000 операциям"),
                ),
                [[("Будущие выплаты", f"calendar:{route}:0")]],
            )
        if route == "calendar":
            return await self.calendar(portfolios, "all", 0)
        if route.startswith("calendar:"):
            _, filter_by, page_number = route.split(":")
            return await self.calendar(portfolios, filter_by, int(page_number))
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
            text = as_list(
                Bold("Динамика капитала по снимкам бота"),
                Italic(f"Последние {days} дн. · {len(points)} снимков"),
                "",
                change_text(points),
            )
            if route == "history":
                results = self.results(portfolios)
                if results:
                    text = as_list(results, "", text)
                if points:
                    image = await asyncio.to_thread(
                        chart_bytes,
                        [p[0].astimezone(self.tz) for p in points],
                        [p[1] for p in points],
                        "Капитал портфеля",
                        "₽",
                        series="Снимки бота",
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

    async def price_chart(self, uid: str, portfolios: Payload) -> Page:
        rows = [[("Карточка", "card:" + uid)]]
        instrument = next(
            (
                p["instrument"]
                for _, p in position_items(portfolios)
                if p.get("instrumentUid") == uid and p.get("instrument")
            ),
            None,
        )
        if instrument is None:
            candles, metadata = await asyncio.gather(
                self.market.candles(uid), self.market.instrument(uid), return_exceptions=True
            )
            if isinstance(candles, BaseException):
                raise candles
            instrument = {} if isinstance(metadata, BaseException) else metadata
        else:
            candles = await self.market.candles(uid)
        if not candles:
            return "Завершённых свечей за период нет.", rows

        title = instrument_label(instrument, "График цены")
        unit = (
            "%"
            if instrument.get("instrumentType") == "bond"
            else instrument.get("currency", "").upper()
        )
        image = await asyncio.to_thread(
            chart_bytes,
            [timestamp(c["time"]).astimezone(self.tz) for c in candles],
            [quotation(c["close"]) for c in candles],
            title,
            unit,
            series="Закрытие дня",
        )
        return ChartPage(as_list(Bold(title), Italic("Дневные свечи за 90 дней")), rows, image)

    async def callback_page(self, query: CallbackQuery, message: Message, route: str) -> None:
        key = (message.chat.id, message.message_id)
        if key in self.opening_pages:
            await query.answer("Эта страница уже загружается…")
            return
        self.opening_pages.add(key)
        try:
            section = route.split(":", 1)[0]
            loading = {
                "calendar": "Загружаю календарь выплат…",
                "card": "Открываю карточку…",
                "info": "Загружаю реквизиты бумаги…",
                "chart": "Строю график цены…",
                "history": "Строю график портфеля…",
                "portfolio": "Открываю портфель…",
                "analytics": "Загружаю аналитику…",
                "today": "Собираю отчёт за день…",
                "refresh": "Обновляю данные портфеля…",
            }.get(section)
            await query.answer(loading)
            task = asyncio.create_task(self.render(route, query.from_user.id, message))
            try:
                if loading:
                    done, _ = await asyncio.wait((task,), timeout=0.35)
                    if not done:
                        try:
                            if message.photo:
                                await message.edit_caption(**Bold(loading).as_caption_kwargs())
                            else:
                                await message.edit_text(**Bold(loading).as_kwargs())
                        except TelegramAPIError:
                            LOG.debug("Не удалось показать состояние загрузки")
                page = await task
            except Exception as error:  # noqa: BLE001
                LOG.warning("Обработка запроса прервана (%s)", type(error).__name__)
                detail = str(error) if isinstance(error, BrokerError) else "Попробуйте ещё раз."
                page = (as_list(Bold("Раздел недоступен"), detail), [[("Повторить", route)]])
                if route == "menu":
                    page = (page[0], MENU)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            try:
                await show_page(message, page, route, editing=True)
            except TelegramBadRequest as error:
                if "message is not modified" not in error.message:
                    raise
        finally:
            self.opening_pages.discard(key)

    def owner_profile(self, user_id: int) -> "MonitorBot | None":
        return self if user_id in self.settings.allowed_telegram_user_ids else None

    def router(self, resolver: Callable[[int], "MonitorBot | None"] | None = None) -> Router:
        router = Router()
        access = PrivateAccess(
            self.settings.allowed_telegram_user_ids,
            resolver if resolver is not None else self.owner_profile,
            invitations=resolver is not None,
        )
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
            "reporttime",
            "ai",
        ]

        @router.message(Command(*commands))
        async def command(message: Message, profile: "MonitorBot") -> None:
            assert message.from_user and message.text
            parts = message.text.split(maxsplit=1)
            route = parts[0][1:].split("@", 1)[0]
            user = message.from_user.id
            if route == "ai":
                action = parts[1].strip().lower() if len(parts) == 2 else ""
                if action == "off":
                    profile.ai_chats.pop(user, None)
                    await message.answer("Gemini выключен. Контекст удалён из памяти бота.")
                elif profile.settings.gemini_api_key is None:
                    await message.answer("Gemini ещё не настроен на сервере.")
                elif action == "portfolio":
                    await message.answer(
                        "Этот режим отправляет Google состав и суммы по классам активов "
                        "выбранных счетов вместе с вопросами. Номера счетов и токены "
                        "не прикладываются. Google может использовать данные бесплатного тарифа "
                        "для улучшения продуктов. Включить: /ai portfolio on."
                    )
                elif action == "portfolio on":
                    profile.ai_chats[user] = GeminiChat(with_portfolio=True)
                    await message.answer(
                        "Анализ портфеля включён. Спроси, например, «Оцени соотношение "
                        "облигаций и фондов». Чтобы вернуться к чату без портфеля, отправь /ai on."
                    )
                elif action == "on":
                    profile.ai_chats[user] = GeminiChat()
                    await message.answer(
                        "Gemini включён. Пиши вопрос прямо в чат. Google получит текст "
                        "вопросов и несколько последних реплик. Не отправляй личные данные. "
                        "Для отключения отправь /ai off."
                    )
                else:
                    await message.answer(
                        "Gemini получает текст вопросов и несколько последних реплик. "
                        "Бот не прикладывает данные портфеля. На бесплатном тарифе Google "
                        "может использовать текст для улучшения продуктов. "
                        "Обычный чат: /ai on. Анализ портфеля: /ai portfolio. Выключить: /ai off."
                    )
                return
            if route == "reporttime":
                local_time = parts[1].strip() if len(parts) == 2 else ""
                if not re.fullmatch(REPORT_TIME_PATTERN, local_time):
                    await message.answer(
                        f"Формат: /reporttime 20:30. Часовой пояс: {profile.tz.key}."
                    )
                    return
                schedule_page = await profile.daily_settings(
                    "daily:time:" + local_time.replace(":", ""), user
                )
                await show_page(message, schedule_page, "daily", editing=False)
                return
            if route == "alert":
                args = parts[1].split() if len(parts) == 2 else []
                try:
                    uid, direction, level = args
                    threshold = parse_threshold(level)
                    if direction not in {"above", "below"} or len(uid) != 36:
                        raise ValueError
                except ValueError:
                    await message.answer("Формат: /alert UID above 100.50")
                    return
                item = await profile.alert_instrument(uid)
                await save_alert(
                    profile.store,
                    user,
                    uid,
                    cast(AlertDirection, direction),
                    threshold,
                    instrument=item,
                )
                await message.answer("Одноразовый ценовой порог сохранён.")
                return
            if route == "clearalerts":
                await clear_alerts(profile.store, user)
                await message.answer("Правила отключены.")
                return
            page: Page
            if route == "position" and len(parts) > 1:
                page = await profile.search(parts[1])
            else:
                route = {
                    "start": "menu",
                    "stocks": "stocks:0",
                    "bonds": "bonds:0",
                    "position": "search",
                }.get(route, route)
                page = await profile.render(route, user, message)
            await show_page(message, page, route, editing=False)

        @router.callback_query(
            F.data.regexp(
                r"^(menu|portfolio|refresh|(?:stocks|bonds):[0-9]{1,6}|(?:card|info|chart|scope):"
                r"[A-Za-z0-9_-]{1,58}|dividends|coupons|calendar(?::(?:all|coupons|dividends):[0-9]{1,3})?|"
                r"history|analytics|search|"
                r"daily(?::(?:times|preview|mode:(?:off|main|evening|both)|time:[0-9]{4}))?|"
                rf"levels(?::[0-9]{{1,6}})?|level:(?:pick:[0-9]{{1,6}}|paper:{ALERT_UID}|"
                rf"(?:set|drop):[ab]:{ALERT_UID})|"
                r"alerts|reports|today|week|month|year|csv|xlsx|settings)$"
            )
        )
        async def callback(query: CallbackQuery, profile: "MonitorBot") -> None:
            assert isinstance(query.message, Message) and query.data
            if query.data == "search" and query.from_user.id in profile.ai_chats:
                await query.answer()
                prompt = await query.message.answer(
                    "Ответь на это сообщение тикером, ISIN или названием эмитента.",
                    reply_markup=ForceReply(selective=True),
                )
                profile.search_prompts[query.from_user.id] = prompt.message_id
            elif query.data.startswith("level:set:"):
                _, _, side, uid = query.data.split(":")
                await query.answer("Введите цену в ответ на сообщение.")
                await profile.prompt_alert(
                    query.message, query.from_user.id, uid, ALERT_DIRECTIONS[side]
                )
            else:
                await profile.callback_page(query, query.message, query.data)

        @router.message(F.text & ~F.text.startswith("/"))
        async def search_message(message: Message, profile: "MonitorBot") -> None:
            assert message.from_user is not None
            user = message.from_user.id
            if await profile.accept_alert_input(message, user):
                return
            reply = message.reply_to_message
            in_search = reply is not None and reply.message_id == profile.search_prompts.get(user)
            chat = profile.ai_chats.get(user)
            if chat is not None and not in_search:
                context = None
                if chat.with_portfolio:
                    try:
                        at, portfolios, _ = await profile.current(user)
                    except BrokerError:
                        context = "Свежий снимок недоступен. Сообщи об этом при вопросе о портфеле."
                    else:
                        context = portfolio_context(at, portfolios, profile.tz)
                answer = await chat.answer(profile.settings, (message.text or "").strip(), context)
                if profile.ai_chats.get(user) is chat:
                    await message.answer(answer, parse_mode=None)
                return
            if in_search:
                profile.search_prompts.pop(user, None)
            text, rows = await profile.search(message.text or "")
            await message.answer(text, reply_markup=keyboard(rows + [[("Главное меню", "menu")]]))

        return router
