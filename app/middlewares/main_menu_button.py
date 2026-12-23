"""Ставит постоянную кнопку «🏠 Главное меню» после первого действия пользователя в личке."""

from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.config import settings
from app.handlers.main_menu_button import ensure_main_menu_button


logger = structlog.get_logger(__name__)


class MainMenuButtonMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        result = await handler(event, data)

        if not settings.MAIN_MENU_REPLY_BUTTON_ENABLED:
            return result
        db_user = data.get('db_user')
        bot = data.get('bot')
        if db_user is None or bot is None or not getattr(db_user, 'telegram_id', None):
            return result

        chat = None
        if isinstance(event, Message):
            chat = event.chat
        elif isinstance(event, CallbackQuery) and event.message:
            chat = event.message.chat
        if chat is None or chat.type != ChatType.PRIVATE:
            return result

        try:
            await ensure_main_menu_button(bot, db_user.telegram_id, db_user.language)
        except Exception:
            logger.warning('Сбой установки кнопки «Главное меню»', exc_info=True)
        return result
