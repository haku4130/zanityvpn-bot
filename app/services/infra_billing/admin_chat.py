"""Какие апдейты админ-чата относятся к автоучёту оплат (кнопки ibill: и ответы на промпты)."""

import re

from aiogram.types import CallbackQuery, Message, TelegramObject

from app.config import settings


CALLBACK_PREFIX = 'ibill:'
PROMPT_MARKER_RE = re.compile(r'· запись #(\d+)')


def prompt_record_id(message: Message) -> int | None:
    """id записи из промпта бота, на который ответили; None — это не ответ на промпт."""
    prompt = message.reply_to_message
    if prompt is None or prompt.from_user is None or not prompt.from_user.is_bot:
        return None
    bot = message.bot
    if bot is not None and prompt.from_user.id != bot.id:
        return None
    match = PROMPT_MARKER_RE.search(prompt.text or '')
    return int(match.group(1)) if match else None


def is_infra_billing_admin_chat_event(event: TelegramObject) -> bool:
    chat_id = settings.get_admin_notifications_chat_id()
    if chat_id is None:
        return False
    if isinstance(event, CallbackQuery):
        return (
            event.message is not None
            and event.message.chat.id == chat_id
            and (event.data or '').startswith(CALLBACK_PREFIX)
        )
    if isinstance(event, Message):
        return event.chat.id == chat_id and prompt_record_id(event) is not None
    return False
