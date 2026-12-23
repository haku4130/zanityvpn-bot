"""Постоянная reply-кнопка «🏠 Главное меню»: установка подсказкой и нажатие."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Chat, Message, User as TgUser

from app.config import settings
from app.handlers import main_menu_button as mmb
from app.middlewares.main_menu_button import MainMenuButtonMiddleware


class FakeCache:
    def __init__(self):
        self.store = {}

    async def setnx(self, key, value, expire=None):
        if key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        return self.store.pop(key, None) is not None


@pytest.fixture
def fake_cache(monkeypatch):
    fake = FakeCache()
    monkeypatch.setattr(mmb, 'cache', fake)
    monkeypatch.setattr(mmb, '_installed', set())
    monkeypatch.setattr(settings, 'MAIN_MENU_REPLY_BUTTON_ENABLED', True)
    return fake


def _db_user(telegram_id=111, language='ru'):
    return SimpleNamespace(
        id=1,
        telegram_id=telegram_id,
        language=language,
        subscriptions=[],
        subscription=None,
        has_had_paid_subscription=False,
        balance_kopeks=0,
    )


def _private_message(text='x', chat_type=ChatType.PRIVATE):
    return Message.model_construct(
        message_id=1,
        date=0,
        text=text,
        chat=Chat.model_construct(id=111, type=chat_type),
        from_user=TgUser.model_construct(id=111, is_bot=False, first_name='A'),
    )


def test_button_texts_are_recognised_for_ru_and_en():
    assert mmb.button_text('ru') == '🏠 Главное меню'
    assert mmb.button_text('en') == '🏠 Main menu'
    assert mmb.is_main_menu_button_text('🏠 Главное меню')
    assert mmb.is_main_menu_button_text('🏠 Main menu')
    assert not mmb.is_main_menu_button_text('Главное меню')
    assert not mmb.is_main_menu_button_text(None)


def test_keyboard_is_persistent_and_compact():
    keyboard = mmb.main_menu_reply_keyboard('ru')

    assert keyboard.is_persistent is True
    assert keyboard.resize_keyboard is True
    assert not keyboard.one_time_keyboard
    assert [[button.text for button in row] for row in keyboard.keyboard] == [['🏠 Главное меню']]


@pytest.mark.asyncio
async def test_ensure_sends_hint_with_keyboard_only_once(fake_cache):
    bot = MagicMock()
    bot.send_message = AsyncMock()

    await mmb.ensure_main_menu_button(bot, 111, 'ru')
    await mmb.ensure_main_menu_button(bot, 111, 'ru')

    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs['chat_id'] == 111
    assert kwargs['reply_markup'].keyboard[0][0].text == '🏠 Главное меню'


@pytest.mark.asyncio
async def test_ensure_skips_when_flag_in_redis_survived_restart(fake_cache):
    fake_cache.store['main_menu_button:v1:111'] = 1
    bot = MagicMock()
    bot.send_message = AsyncMock()

    await mmb.ensure_main_menu_button(bot, 111, 'ru')

    bot.send_message.assert_not_awaited()
    assert 111 in mmb._installed


@pytest.mark.asyncio
async def test_ensure_retries_after_send_failure(fake_cache):
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=[RuntimeError('blocked'), None])

    await mmb.ensure_main_menu_button(bot, 111, 'ru')
    assert 'main_menu_button:v1:111' not in fake_cache.store

    await mmb.ensure_main_menu_button(bot, 111, 'ru')
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_ensure_disabled_by_flag(fake_cache, monkeypatch):
    monkeypatch.setattr(settings, 'MAIN_MENU_REPLY_BUTTON_ENABLED', False)
    bot = MagicMock()
    bot.send_message = AsyncMock()

    await mmb.ensure_main_menu_button(bot, 111, 'ru')

    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_without_redis_sends_nothing(monkeypatch):
    monkeypatch.setattr(mmb, '_installed', set())
    monkeypatch.setattr(settings, 'MAIN_MENU_REPLY_BUTTON_ENABLED', True)
    dead_cache = MagicMock()
    dead_cache.setnx = AsyncMock(return_value=False)
    dead_cache.get = AsyncMock(return_value=None)
    monkeypatch.setattr(mmb, 'cache', dead_cache)
    bot = MagicMock()
    bot.send_message = AsyncMock()

    await mmb.ensure_main_menu_button(bot, 111, 'ru')

    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_middleware_installs_after_handler_in_private_chat(fake_cache):
    order = []
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=lambda **kwargs: order.append('hint'))

    async def handler(event, data):
        order.append('handler')
        return 'ok'

    result = await MainMenuButtonMiddleware()(handler, _private_message(), {'db_user': _db_user(), 'bot': bot})

    assert result == 'ok'
    assert order == ['handler', 'hint']


@pytest.mark.asyncio
async def test_middleware_ignores_groups_and_unknown_users(fake_cache):
    bot = MagicMock()
    bot.send_message = AsyncMock()
    handler = AsyncMock(return_value=None)
    middleware = MainMenuButtonMiddleware()

    await middleware(handler, _private_message(chat_type=ChatType.SUPERGROUP), {'db_user': _db_user(), 'bot': bot})
    await middleware(handler, _private_message(), {'db_user': None, 'bot': bot})
    callback = CallbackQuery.model_construct(
        id='1', from_user=TgUser.model_construct(id=111), chat_instance='c', message=None
    )
    await middleware(handler, callback, {'db_user': _db_user(), 'bot': bot})

    bot.send_message.assert_not_awaited()
    assert handler.await_count == 3


@pytest.mark.asyncio
async def test_button_press_clears_state_and_opens_menu(fake_cache, monkeypatch):
    message = MagicMock()
    message.chat.type = ChatType.PRIVATE
    message.delete = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()
    keyboard = object()

    monkeypatch.setattr(mmb, 'has_subscription_checkout_draft', AsyncMock(return_value=False))
    monkeypatch.setattr(mmb.user_cart_service, 'has_user_cart', AsyncMock(return_value=False))
    monkeypatch.setattr(mmb.MainMenuButtonService, 'get_buttons_for_user', AsyncMock(return_value=[]))
    build_keyboard = AsyncMock(return_value=keyboard)
    monkeypatch.setattr(mmb, 'get_main_menu_keyboard_async', build_keyboard)
    send_rich = AsyncMock(return_value=True)
    monkeypatch.setattr(mmb, 'try_answer_rich_main_menu', send_rich)

    db_user = _db_user()
    await mmb.handle_main_menu_button(message, state, db_user, MagicMock())

    state.clear.assert_awaited_once()
    message.delete.assert_awaited_once()
    send_rich.assert_awaited_once()
    assert send_rich.await_args.args[4] is keyboard
    # Нажатие = кнопка уже стоит: подсказку после меню не шлём.
    assert 111 in mmb._installed


@pytest.mark.asyncio
async def test_button_press_falls_back_to_classic_menu(fake_cache, monkeypatch):
    message = MagicMock()
    message.chat.type = ChatType.PRIVATE
    message.delete = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()

    monkeypatch.setattr(mmb, 'has_subscription_checkout_draft', AsyncMock(return_value=False))
    monkeypatch.setattr(mmb.user_cart_service, 'has_user_cart', AsyncMock(return_value=False))
    monkeypatch.setattr(mmb.MainMenuButtonService, 'get_buttons_for_user', AsyncMock(return_value=[]))
    monkeypatch.setattr(mmb, 'get_main_menu_keyboard_async', AsyncMock(return_value='kb'))
    monkeypatch.setattr(mmb, 'try_answer_rich_main_menu', AsyncMock(return_value=False))

    from app.handlers import start

    monkeypatch.setattr(start, 'get_main_menu_text', AsyncMock(return_value='menu'))
    answer = AsyncMock()
    monkeypatch.setattr(start, 'answer_menu_with_media', answer)

    await mmb.handle_main_menu_button(message, state, _db_user(), MagicMock())

    answer.assert_awaited_once()
    assert answer.await_args.args[1:3] == ('menu', 'kb')


@pytest.mark.asyncio
async def test_button_press_without_account_does_nothing(fake_cache):
    message = MagicMock()
    message.chat.type = ChatType.PRIVATE
    message.delete = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()

    await mmb.handle_main_menu_button(message, state, None, MagicMock())

    state.clear.assert_not_awaited()
    message.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_registered_filters_match_only_button_text_in_private_chat():
    from aiogram import Dispatcher

    dp = Dispatcher()
    mmb.register_handlers(dp)
    (handler,) = dp.message.handlers

    async def matches(message):
        passed, _ = await handler.check(message)
        return passed

    assert await matches(_private_message('🏠 Главное меню'))
    assert await matches(_private_message('🏠 Main menu'))
    assert not await matches(_private_message('привет'))
    assert not await matches(_private_message('🏠 Главное меню', chat_type=ChatType.SUPERGROUP))
