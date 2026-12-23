"""Постоянная reply-кнопка «🏠 Главное меню» внизу чата.

Reply-клавиатуру нельзя прицепить к сообщению меню (у него inline-кнопки), поэтому она ставится
один раз отдельным сообщением-подсказкой; дальше Telegram держит её сам (is_persistent).
"""

import structlog
from aiogram import Bot, Dispatcher, F, types
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User
from app.keyboards.inline import get_main_menu_keyboard_async
from app.localization.fork_text import fork_text
from app.localization.texts import get_texts
from app.services.main_menu_button_service import MainMenuButtonService
from app.services.subscription_checkout_service import (
    has_subscription_checkout_draft,
    should_offer_checkout_resume,
)
from app.services.support_settings_service import SupportSettingsService
from app.services.user_cart_service import user_cart_service
from app.utils.cache import cache
from app.utils.rich_menu import try_answer_rich_main_menu


logger = structlog.get_logger(__name__)

BUTTON_TEXT_KEY = 'MAIN_MENU_BUTTON'
BUTTON_TEXT_DEFAULT = '🏠 Главное меню'
_INSTALLED_KEY = 'main_menu_button:v1:{telegram_id}'

# Чтобы не ходить в Redis на каждое нажатие; сбрасывается рестартом.
_installed: set[int] = set()


def button_text(language: str) -> str:
    return get_texts(language).t(BUTTON_TEXT_KEY, BUTTON_TEXT_DEFAULT)


def is_main_menu_button_text(text: str | None) -> bool:
    if not text:
        return False
    languages = {*settings.get_available_languages(), settings.DEFAULT_LANGUAGE}
    return text in {button_text(language) for language in languages}


def main_menu_reply_keyboard(language: str) -> types.ReplyKeyboardMarkup:
    return types.ReplyKeyboardMarkup(
        keyboard=[[types.KeyboardButton(text=button_text(language))]],
        resize_keyboard=True,
        is_persistent=True,
    )


async def _mark_installed(telegram_id: int) -> bool:
    """True, если пометка поставлена сейчас; False — уже стояла или Redis недоступен."""
    if telegram_id in _installed:
        return False
    newly_set = await cache.setnx(_INSTALLED_KEY.format(telegram_id=telegram_id), 1)
    if newly_set or await cache.get(_INSTALLED_KEY.format(telegram_id=telegram_id)):
        _installed.add(telegram_id)
    return newly_set


async def ensure_main_menu_button(bot: Bot, telegram_id: int, language: str) -> None:
    """Ставит кнопку подсказкой, если пользователю её ещё не ставили."""
    if not settings.MAIN_MENU_REPLY_BUTTON_ENABLED:
        return
    if not await _mark_installed(telegram_id):
        return
    texts = get_texts(language)
    try:
        await bot.send_message(
            chat_id=telegram_id,
            text=fork_text(
                texts,
                'FORK_MAIN_MENU_BUTTON_HINT',
                '👇 Кнопка «🏠 Главное меню» теперь всегда внизу — открывает меню из любого раздела.',
            ),
            reply_markup=main_menu_reply_keyboard(language),
        )
    except Exception as error:
        # Не поставили — пусть попробует следующее действие пользователя.
        _installed.discard(telegram_id)
        await cache.delete(_INSTALLED_KEY.format(telegram_id=telegram_id))
        logger.warning('Не удалось поставить кнопку «Главное меню»', telegram_id=telegram_id, error=str(error))


async def handle_main_menu_button(
    message: types.Message,
    state: FSMContext,
    db_user: User | None,
    db: AsyncSession,
) -> None:
    if db_user is None:
        return

    await state.clear()
    # Кнопка уже у пользователя: подсказка после меню не нужна.
    await _mark_installed(db_user.telegram_id)

    try:
        await message.delete()
    except TelegramAPIError:
        pass

    texts = get_texts(db_user.language)
    subscriptions = getattr(db_user, 'subscriptions', None) or []
    has_active_subscription = any(
        sub.is_active or getattr(sub, 'actual_status', None) == 'limited' for sub in subscriptions
    )

    draft_exists = await has_subscription_checkout_draft(db_user.id)
    try:
        has_saved_cart = await user_cart_service.has_user_cart(db_user.id)
    except Exception as error:
        logger.error('Ошибка проверки сохраненной корзины', db_user_id=db_user.id, error=error)
        has_saved_cart = False

    is_admin = settings.is_admin(db_user.telegram_id)
    is_moderator = (not is_admin) and SupportSettingsService.is_moderator(db_user.telegram_id)
    custom_buttons = []
    if not settings.is_text_main_menu_mode():
        custom_buttons = await MainMenuButtonService.get_buttons_for_user(
            db,
            is_admin=is_admin,
            has_active_subscription=has_active_subscription,
            subscription_is_active=has_active_subscription,
        )

    keyboard = await get_main_menu_keyboard_async(
        db=db,
        user=db_user,
        language=db_user.language,
        is_admin=is_admin,
        is_moderator=is_moderator,
        has_had_paid_subscription=db_user.has_had_paid_subscription,
        has_active_subscription=has_active_subscription,
        subscription_is_active=has_active_subscription,
        balance_kopeks=db_user.balance_kopeks,
        subscription=db_user.subscription,
        show_resume_checkout=should_offer_checkout_resume(db_user, draft_exists),
        has_saved_cart=has_saved_cart,
        custom_buttons=custom_buttons,
    )

    if not await try_answer_rich_main_menu(message, db_user, texts, db, keyboard):
        from app.handlers.start import answer_menu_with_media, get_main_menu_text

        menu_text = await get_main_menu_text(db_user, texts, db)
        await answer_menu_with_media(message, menu_text, keyboard, db)


def register_handlers(dp: Dispatcher) -> None:
    # Без фильтра состояния: кнопка выводит в меню из любого ввода (сумма, промокод, тикет).
    dp.message.register(
        handle_main_menu_button,
        F.chat.type == ChatType.PRIVATE,
        F.text.func(is_main_menu_button_text),
    )
