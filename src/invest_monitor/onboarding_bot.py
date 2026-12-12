import logging
import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from .tenants import TenantManager

LOG = logging.getLogger(__name__)
USER_ID = re.compile(r"[1-9][0-9]{0,15}")
CONFIRM_CODE = re.compile(r"[0-9A-F]{8}")


def identity_router() -> Router:
    router = Router()
    router.message.filter(F.chat.type == "private", F.from_user)

    @router.message(Command("id"))
    async def show_id(message: Message) -> None:
        assert message.from_user is not None
        await message.answer(f"Ваш Telegram ID: {message.from_user.id}")

    return router


def invitation_router(manager: TenantManager, origin: str, owners: set[int]) -> Router:
    router = Router()
    router.message.filter(F.chat.type == "private", F.from_user)

    @router.message(Command("invite", "revoke"), F.from_user.id.in_(owners))
    async def manage(message: Message) -> None:
        assert message.text is not None
        parts = message.text.split()
        action = parts[0].split("@", 1)[0]
        if len(parts) != 2 or not USER_ID.fullmatch(parts[1]) or int(parts[1]) >= 2**52:
            await message.answer(
                f"Формат: {action} TELEGRAM_ID. Пользователь узнает его через /id."
            )
            return
        user = int(parts[1])
        if user in owners:
            await message.answer("Этот Telegram ID относится к настройкам владельца.")
            return
        if action == "/invite":
            await manager.registry.invite(user)
            await message.answer(
                f"Приглашение для {user} готово. Попросите пользователя открыть бота и отправить /connect."
            )
        else:
            await manager.disconnect(user, revoke=True)
            await message.answer(f"Доступ для {user} закрыт.")

    @router.message(Command("connect"))
    async def connect(message: Message) -> None:
        assert message.from_user is not None
        user = message.from_user.id
        if manager.resolve(user) is not None:
            response = "Портфель уже подключён. Команда /start открывает меню."
            if user not in owners:
                response += " Для замены токена сначала используйте /disconnect."
            await message.answer(response)
            return
        link = await manager.registry.issue(user)
        if link is None:
            await message.answer("Доступ по приглашению. Передайте владельцу свой /id.")
            return
        await message.answer(
            "Ссылка действует 10 минут. Введите токен только на странице подключения. "
            "После проверки отправьте боту код подтверждения с этой страницы.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="Подключить Т‑Инвестиции", url=f"{origin}/connect#{link}"
                        )
                    ]
                ]
            ),
            protect_content=True,
        )

    @router.message(Command("confirm"))
    async def confirm(message: Message) -> None:
        assert message.from_user is not None and message.text is not None
        parts = message.text.split()
        user = message.from_user.id
        code = parts[1].upper() if len(parts) == 2 else ""
        if user in owners or not CONFIRM_CODE.fullmatch(code):
            await message.answer("Используйте команду /confirm с кодом со страницы подключения.")
            return
        try:
            connected = await manager.confirm(user, code)
        except Exception as error:  # noqa: BLE001
            LOG.warning("Не удалось открыть профиль (%s)", type(error).__name__)
            await message.answer("Не удалось подготовить профиль. Попробуйте снова через /connect.")
            return
        if connected:
            await message.answer("Портфель подключён. Загружаем первый снимок. Откройте /start.")
        else:
            await message.answer("Код неверный или устарел. Проверьте его или запросите /connect.")

    @router.message(Command("disconnect"))
    async def disconnect(message: Message) -> None:
        assert message.from_user is not None
        user = message.from_user.id
        if user in owners:
            await message.answer("Подключение владельца настраивается на сервере.")
            return
        await manager.disconnect(user)
        await message.answer(
            "Подключение отключено. Бот больше не использует этот токен. "
            "Для нового подключения отправьте /connect."
        )

    return router
