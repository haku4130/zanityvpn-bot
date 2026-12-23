"""Кнопки и ответы автоучёта оплат проходят фильтр групп только из админ-чата."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiogram.types import CallbackQuery, Chat, Message, User

import app.middlewares.auth as auth_mw
import app.middlewares.channel_checker as channel_mw
from app.config import settings
from app.middlewares.chat_type_filter import ChatTypeFilterMiddleware
from app.services.infra_billing.admin_chat import is_infra_billing_admin_chat_event


ADMIN_CHAT = -1001234567890
OTHER_CHAT = -1009999999999
BOT = User(id=777, is_bot=True, first_name='bot')
ADMIN = User(id=100200300, is_bot=False, first_name='Admin')


def _use_admin_chat(monkeypatch, chat_id=ADMIN_CHAT) -> None:
    monkeypatch.setattr(type(settings), 'get_admin_notifications_chat_id', lambda self: chat_id)


def _message(chat_id: int, text: str, sender: User, reply_to: Message | None = None, message_id: int = 10) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type='supergroup'),
        from_user=sender,
        text=text,
        reply_to_message=reply_to,
    )


def _callback(chat_id: int, data: str) -> CallbackQuery:
    return CallbackQuery(
        id='1', from_user=ADMIN, chat_instance='ci', data=data, message=_message(chat_id, 'напоминание', BOT)
    )


def _prompt_reply(chat_id: int, prompt: str, author: User = BOT) -> Message:
    return _message(chat_id, '900', ADMIN, reply_to=_message(chat_id, prompt, author, message_id=9), message_id=11)


async def _passes(event) -> bool:
    handler = AsyncMock(return_value='ok')
    result = await ChatTypeFilterMiddleware()(handler, event, {})
    return handler.await_count == 1 and result == 'ok'


async def test_ibill_callback_from_admin_chat_passes(monkeypatch):
    _use_admin_chat(monkeypatch)
    assert await _passes(_callback(ADMIN_CHAT, 'ibill:undo:1'))


async def test_ibill_callback_from_other_group_dropped(monkeypatch):
    _use_admin_chat(monkeypatch)
    assert not await _passes(_callback(OTHER_CHAT, 'ibill:undo:1'))


async def test_other_admin_callback_from_admin_chat_still_dropped(monkeypatch):
    _use_admin_chat(monkeypatch)
    assert not await _passes(_callback(ADMIN_CHAT, 'admin_panel'))


async def test_reply_to_bot_prompt_passes(monkeypatch):
    _use_admin_chat(monkeypatch)
    prompt = '✏️ Новая сумма для NODE-1 · запись #3\nОтветь на это сообщение: 900 или 5.49 $'
    assert await _passes(_prompt_reply(ADMIN_CHAT, prompt))


async def test_plain_message_in_admin_chat_dropped(monkeypatch):
    _use_admin_chat(monkeypatch)
    assert not await _passes(_message(ADMIN_CHAT, 'привет', ADMIN))


async def test_reply_to_human_message_with_marker_dropped(monkeypatch):
    _use_admin_chat(monkeypatch)
    assert not await _passes(_prompt_reply(ADMIN_CHAT, 'цитата · запись #3', author=ADMIN))


async def test_reply_to_prompt_in_other_group_dropped(monkeypatch):
    _use_admin_chat(monkeypatch)
    assert not await _passes(_prompt_reply(OTHER_CHAT, '✏️ Новая сумма для NODE-1 · запись #3'))


async def test_no_admin_chat_configured_drops_everything(monkeypatch):
    _use_admin_chat(monkeypatch, chat_id=None)
    assert not await _passes(_callback(ADMIN_CHAT, 'ibill:undo:1'))


async def test_private_chat_unchanged(monkeypatch):
    _use_admin_chat(monkeypatch)
    private = Message(
        message_id=1, date=datetime.now(UTC), chat=Chat(id=ADMIN.id, type='private'), from_user=ADMIN, text='/start'
    )
    assert await _passes(private)
    assert is_infra_billing_admin_chat_event(private) is False


async def test_channel_checker_skips_billing_events(monkeypatch):
    """Не-админ в админ-чате не получает в группе просьбу подписаться на канал — отказ даст admin_required."""
    _use_admin_chat(monkeypatch)
    monkeypatch.setattr(channel_mw.settings, 'CHANNEL_IS_REQUIRED_SUB', True)
    monkeypatch.setattr(type(settings), 'is_admin', lambda self, telegram_id=None, email=None: False)
    get_channels = AsyncMock(return_value=[{'is_subscribed': False}])
    monkeypatch.setattr(channel_mw.channel_subscription_service, 'get_channels_with_status', get_channels)

    handler = AsyncMock(return_value='ok')
    result = await channel_mw.ChannelCheckerMiddleware()(handler, _callback(ADMIN_CHAT, 'ibill:undo:1'), {})

    assert result == 'ok'
    get_channels.assert_not_awaited()


async def test_auth_lets_unregistered_admin_through_for_billing_events(monkeypatch):
    """Админ без строки в БД (не жал /start) не получает в группе «выполните /start»."""
    _use_admin_chat(monkeypatch)
    monkeypatch.setattr(type(settings), 'is_admin', lambda self, telegram_id=None, email=None: True)

    db = MagicMock()
    db.commit = AsyncMock()

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(auth_mw, 'AsyncSessionLocal', session)
    monkeypatch.setattr(auth_mw, 'get_user_by_telegram_id', AsyncMock(return_value=None))

    seen = SimpleNamespace(data=None)

    async def handler(event, data):
        seen.data = dict(data)
        return 'ok'

    result = await auth_mw.AuthMiddleware()(handler, _callback(ADMIN_CHAT, 'ibill:paid:u:1'), {})

    assert result == 'ok'
    assert seen.data['db_user'] is None
    assert seen.data['is_admin'] is True


async def test_auth_still_blocks_unregistered_user_elsewhere(monkeypatch):
    _use_admin_chat(monkeypatch)
    db = MagicMock()

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(auth_mw, 'AsyncSessionLocal', session)
    monkeypatch.setattr(auth_mw, 'get_user_by_telegram_id', AsyncMock(return_value=None))

    callback = MagicMock(spec=CallbackQuery)
    callback.from_user = SimpleNamespace(id=5, is_bot=False)
    callback.data = 'menu_balance'
    callback.message = None
    callback.answer = AsyncMock()
    handler = AsyncMock()

    assert await auth_mw.AuthMiddleware()(handler, callback, {}) is None
    handler.assert_not_awaited()
    callback.answer.assert_awaited_once()
