"""Кнопки и ответы автоучёта оплат в админ-чате (сервис и API — фейки)."""

import asyncio
import dataclasses
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Dispatcher
from aiogram.types import CallbackQuery, Chat, InaccessibleMessage, Message, User

import app.handlers.admin.infra_billing as handlers
from app.config import settings
from app.external.remnawave_api import InfraBillingNode, RemnaWaveAPIError
from app.services.infra_billing.store import PriceRow, RecordRow


ADMIN_CHAT = -1001234567890
UUID = '0d6f4c3e-8a0b-4c1d-9f2e-3a4b5c6d7e8f'
NEXT = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)
EPOCH = int(NEXT.timestamp())


class FakeApi:
    def __init__(self, next_billing_at: datetime = NEXT) -> None:
        self.nodes = [InfraBillingNode(UUID, None, 'prov-1', 'HostA', 'NODE-1', next_billing_at)]
        self.patches: list[tuple[list[str], datetime]] = []

    async def get_infra_billing_nodes(self) -> list[InfraBillingNode]:
        return list(self.nodes)

    async def update_infra_billing_nodes_date(self, uuids: list[str], next_billing_at: datetime) -> None:
        self.patches.append((uuids, next_billing_at))
        self.nodes = [
            dataclasses.replace(n, next_billing_at=next_billing_at) if n.uuid in uuids else n for n in self.nodes
        ]


def _record(record_id: int = 5, status: str = 'recorded', label: str = 'NODE-1') -> RecordRow:
    return RecordRow(
        id=record_id,
        billing_node_uuid=UUID,
        provider_uuid='prov-1',
        label=label,
        status=status,
        history_uuid='h-1',
        months=1,
        source_amount=Decimal('850.00'),
        source_currency='RUB',
        fx_rate=None,
        amount_rub=Decimal('850.00'),
        paid_on=date(2026, 11, 22),
        old_next_billing_at=NEXT,
        new_next_billing_at=NEXT,
    )


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()

    @asynccontextmanager
    async def get_api_client():
        yield fake

    monkeypatch.setattr(handlers, 'remnawave_service', SimpleNamespace(get_api_client=get_api_client))
    return fake


@pytest.fixture
def service(monkeypatch):
    fake = MagicMock()
    fake.process_node = AsyncMock(return_value='recorded')
    fake.ensure_tracked = AsyncMock()
    fake.cancel = AsyncMock(return_value='↩️ Запись отменена.')
    fake.correct = AsyncMock(return_value=('✏️ Сумма исправлена: 900 ₽.', 6))
    fake.set_price_and_record = AsyncMock(return_value='✅ <b>Оплата учтена</b>')
    fake.get_record = AsyncMock(return_value=_record())
    fake.get_price = AsyncMock(return_value=PriceRow(UUID, 'NODE-1', Decimal(850), 'RUB', NEXT))
    monkeypatch.setattr(handlers, 'infra_billing_autorecord_service', fake)
    return fake


async def _drain() -> None:
    while handlers._background_tasks:
        await asyncio.gather(*list(handlers._background_tasks))


async def _run(handler, event) -> None:
    """Хендлер и запущенная им фоновая обработка."""
    await handler(event)
    await _drain()


@pytest.fixture(autouse=True)
def _clean_prompt_origins():
    handlers._prompt_origins.clear()
    yield
    handlers._prompt_origins.clear()


@pytest.fixture(autouse=True)
def admin(monkeypatch):
    monkeypatch.setattr(type(settings), 'is_admin', lambda self, telegram_id=None, email=None: True)
    monkeypatch.setattr(type(settings), 'get_admin_notifications_chat_id', lambda self: ADMIN_CHAT)


def _bot_message(text: str = 'напоминание') -> MagicMock:
    message = MagicMock(spec=Message)
    message.chat = SimpleNamespace(id=ADMIN_CHAT, type='supergroup')
    message.message_id = 100
    message.message_thread_id = 7
    message.text = text
    message.from_user = SimpleNamespace(id=777, is_bot=True)
    message.answer = AsyncMock()
    message.reply = AsyncMock()
    return message


def _callback(data: str) -> MagicMock:
    callback = MagicMock(spec=CallbackQuery)
    callback.data = data
    callback.from_user = SimpleNamespace(id=100200300, is_bot=False, username='admin')
    callback.message = _bot_message()
    callback.answer = AsyncMock()
    callback.bot = MagicMock()
    callback.bot.edit_message_reply_markup = AsyncMock()
    return callback


def _reply(text: str, prompt: str) -> MagicMock:
    message = MagicMock(spec=Message)
    message.chat = SimpleNamespace(id=ADMIN_CHAT, type='supergroup')
    message.text = text
    message.from_user = SimpleNamespace(id=100200300, is_bot=False, username='admin')
    message.reply_to_message = _bot_message(prompt)
    message.reply_to_message.message_id = 200
    message.reply = AsyncMock()
    message.answer = AsyncMock()
    message.bot = MagicMock()
    message.bot.id = 777
    message.bot.edit_message_reply_markup = AsyncMock()
    return message


def _buttons(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


FIX_PROMPT = '✏️ Новая сумма для NODE-1 · запись #5\nОтветь на это сообщение суммой в рублях: 900'
PRICE_PROMPT = '💰 Цена за месяц для NODE-1 · запись #5\nОтветь на это сообщение суммой в рублях: 850'
DEC_24 = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)


async def test_paid_button_patches_and_processes_once(api, service):
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')

    await _run(handlers.handle_paid, callback)

    assert api.patches == [([UUID], datetime(2026, 12, 24, 1, 0, tzinfo=UTC))]
    service.process_node.assert_awaited_once_with(UUID, paid_next_billing_at=DEC_24)
    callback.answer.assert_awaited_once_with('Отмечено ✓')
    callback.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=ADMIN_CHAT, message_id=100, reply_markup=None
    )
    callback.message.reply.assert_not_awaited()


async def test_paid_button_answers_before_processing(api, service):
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')
    order: list[str] = []
    callback.answer.side_effect = lambda *a, **k: order.append('answer')
    service.process_node.side_effect = lambda uuid, **kwargs: order.append('process') or 'recorded'

    await _run(handlers.handle_paid, callback)

    assert order == ['answer', 'process']


async def test_paid_button_seeds_tracking_before_patch(api, service):
    """Без строки состояния сдвиг не распознаётся: запомнить дату до PATCH, иначе оплата теряется."""
    order: list[str] = []
    service.ensure_tracked.side_effect = lambda node: order.append(f'track {node.next_billing_at:%m-%d}')
    patch = api.update_infra_billing_nodes_date

    async def tracked_patch(uuids, next_billing_at):
        order.append('patch')
        await patch(uuids, next_billing_at)

    api.update_infra_billing_nodes_date = tracked_patch
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')

    await _run(handlers.handle_paid, callback)

    assert order == ['track 11-24', 'patch']


async def test_paid_button_tracking_error_alerts_without_patch(api, service):
    service.ensure_tracked.side_effect = RuntimeError('db down')
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')

    await _run(handlers.handle_paid, callback)

    assert api.patches == []
    service.process_node.assert_not_awaited()
    assert callback.answer.await_args.kwargs == {'show_alert': True}


@pytest.mark.parametrize(
    ('current', 'expected'),
    [
        (datetime(2027, 1, 30, 21, 0, tzinfo=UTC), datetime(2027, 2, 27, 21, 0, tzinfo=UTC)),
        (datetime(2027, 3, 30, 21, 0, tzinfo=UTC), datetime(2027, 4, 29, 21, 0, tzinfo=UTC)),
    ],
)
async def test_paid_button_adds_month_in_moscow(service, monkeypatch, current, expected):
    fake = FakeApi(current)

    @asynccontextmanager
    async def get_api_client():
        yield fake

    monkeypatch.setattr(handlers, 'remnawave_service', SimpleNamespace(get_api_client=get_api_client))
    callback = _callback(f'ibill:paid:{UUID}:{int(current.timestamp())}')

    await _run(handlers.handle_paid, callback)

    assert fake.patches == [([UUID], expected)]
    service.process_node.assert_awaited_once_with(UUID, paid_next_billing_at=expected)


async def test_paid_button_stale_epoch_alerts_and_does_nothing(api, service):
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH - 86400}')

    await _run(handlers.handle_paid, callback)

    assert api.patches == []
    service.process_node.assert_not_awaited()
    callback.answer.assert_awaited_once_with('Уже отмечено: дата оплаты в панели изменилась.', show_alert=True)


async def test_double_paid_click_second_is_stale(api, service):
    data = f'ibill:paid:{UUID}:{EPOCH}'
    first, second = _callback(data), _callback(data)

    await _run(handlers.handle_paid, first)
    await _run(handlers.handle_paid, second)

    assert len(api.patches) == 1
    service.process_node.assert_awaited_once_with(UUID, paid_next_billing_at=DEC_24)
    second.answer.assert_awaited_once_with('Уже отмечено: дата оплаты в панели изменилась.', show_alert=True)


async def test_paid_button_unknown_node_is_stale(api, service):
    api.nodes = []
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')

    await _run(handlers.handle_paid, callback)

    assert api.patches == []
    callback.answer.assert_awaited_once_with('Уже отмечено: дата оплаты в панели изменилась.', show_alert=True)


@pytest.mark.parametrize(
    ('outcome', 'text'),
    [
        ('failed', '⚠️ Дату перенёс, но оплату в панель записать не удалось — повторю автоматически.'),
        ('deferred', '⏳ Дату перенёс, запись оплаты отложена (нет курса ЦБ или неизвестная валюта цены) — сообщу.'),
        (
            'noop',
            'ℹ️ Дату перенёс, но оплата не записана: сдвиг не распознан как оплата. Проверь историю платежей в панели.',
        ),
    ],
)
async def test_paid_button_reports_unrecorded_outcomes(api, service, outcome, text):
    service.process_node.return_value = outcome
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')

    await _run(handlers.handle_paid, callback)

    callback.message.reply.assert_awaited_once_with(text, parse_mode='HTML', reply_markup=None)


async def test_paid_button_on_old_reminder_replies_to_infrastructure_topic(api, service, monkeypatch):
    """Сообщение старше 48 ч приходит как InaccessibleMessage: топика нет — пишем в топик инфраструктуры."""
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_INFRASTRUCTURE_TOPIC_ID', 8)
    service.process_node.return_value = 'deferred'
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')
    callback.message = InaccessibleMessage(chat=Chat(id=ADMIN_CHAT, type='supergroup'), message_id=100)
    callback.bot.send_message = AsyncMock()

    await _run(handlers.handle_paid, callback)

    callback.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=ADMIN_CHAT, message_id=100, reply_markup=None
    )
    callback.bot.send_message.assert_awaited_once_with(
        ADMIN_CHAT,
        '⏳ Дату перенёс, запись оплаты отложена (нет курса ЦБ или неизвестная валюта цены) — сообщу.',
        parse_mode='HTML',
        reply_markup=None,
        message_thread_id=8,
    )


async def test_paid_button_edit_error_is_swallowed(api, service):
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')
    callback.bot.edit_message_reply_markup.side_effect = RuntimeError('message to edit not found')

    await _run(handlers.handle_paid, callback)

    service.process_node.assert_awaited_once_with(UUID, paid_next_billing_at=DEC_24)
    callback.answer.assert_awaited_once_with('Отмечено ✓')


async def test_paid_button_patch_error_alerts(api, service):
    api.update_infra_billing_nodes_date = AsyncMock(side_effect=RemnaWaveAPIError('panel down', 502))
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')

    await _run(handlers.handle_paid, callback)

    service.process_node.assert_not_awaited()
    text = callback.answer.await_args.args[0]
    assert text.startswith('⚠️ Не получилось: ')
    assert callback.answer.await_args.kwargs == {'show_alert': True}


async def test_non_admin_callback_denied(api, service, monkeypatch):
    monkeypatch.setattr(type(settings), 'is_admin', lambda self, telegram_id=None, email=None: False)
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')

    await _run(handlers.handle_paid, callback)

    assert api.patches == []
    service.process_node.assert_not_awaited()
    assert callback.answer.await_args.kwargs == {'show_alert': True}


async def test_undo_cancels_and_replies(service):
    callback = _callback('ibill:undo:5')

    await _run(handlers.handle_undo, callback)

    service.cancel.assert_awaited_once_with(5)
    callback.answer.assert_awaited_once_with()
    callback.message.reply.assert_awaited_once_with('↩️ Запись отменена.', parse_mode='HTML', reply_markup=None)
    callback.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=ADMIN_CHAT, message_id=100, reply_markup=None
    )


async def test_undo_error_replies_with_retry_text(service):
    service.cancel.side_effect = RemnaWaveAPIError('Internal <error>', 500)
    callback = _callback('ibill:undo:5')

    await _run(handlers.handle_undo, callback)

    text = callback.message.reply.await_args.args[0]
    assert text == '⚠️ Не получилось: Internal &lt;error&gt;. Попробуй ещё раз позже.'
    callback.bot.edit_message_reply_markup.assert_not_awaited()


@pytest.mark.parametrize(
    ('kind', 'status', 'prompt'), [('fix', 'recorded', FIX_PROMPT), ('price', 'pending', PRICE_PROMPT)]
)
async def test_prompt_button_sends_force_reply(service, kind, status, prompt):
    service.get_record.return_value = _record(status=status)
    callback = _callback(f'ibill:{kind}:5')

    await _run(handlers.handle_prompt_button, callback)

    callback.message.answer.assert_awaited_once()
    args, kwargs = callback.message.answer.await_args
    assert args[0] == prompt
    assert kwargs['parse_mode'] == 'HTML'
    assert kwargs['reply_markup'].force_reply is True
    assert kwargs['reply_markup'].selective is False
    callback.answer.assert_awaited_once_with()


@pytest.mark.parametrize(
    ('kind', 'status', 'price', 'expected'),
    [
        (
            'fix',
            'recorded',
            PriceRow(UUID, 'NODE-1', Decimal('4.25'), 'usd', NEXT),
            (
                '✏️ Новая сумма для NODE-1 · запись #5\n'
                'Ответь на это сообщение суммой в долларах: 5.49 (или 345 ₽, если в рублях)'
            ),
        ),
        (
            'price',
            'pending',
            None,
            '💰 Цена за месяц для NODE-1 · запись #5\nОтветь на это сообщение суммой в рублях: 850',
        ),
        (
            'price',
            'pending',
            PriceRow(UUID, 'NODE-1', None, None, NEXT),
            '💰 Цена за месяц для NODE-1 · запись #5\nОтветь на это сообщение суммой в рублях: 850',
        ),
    ],
)
async def test_prompt_button_names_default_currency(service, kind, status, price, expected):
    service.get_record.return_value = _record(status=status)
    service.get_price.return_value = price
    callback = _callback(f'ibill:{kind}:5')

    await _run(handlers.handle_prompt_button, callback)

    service.get_price.assert_awaited_once_with(UUID)
    assert callback.message.answer.await_args.args[0] == expected


async def test_prompt_button_inactive_record_alerts(service):
    service.get_record.return_value = _record(status='cancelled')
    callback = _callback('ibill:fix:5')

    await _run(handlers.handle_prompt_button, callback)

    callback.message.answer.assert_not_awaited()
    callback.answer.assert_awaited_once_with('Запись уже не активна.', show_alert=True)


async def test_reply_garbage_amount_asks_again(service):
    message = _reply('пятьсот', FIX_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    message.reply.assert_awaited_once_with('Не понял сумму. Пример: 900 или 5.49 $')
    service.correct.assert_not_awaited()
    service.set_price_and_record.assert_not_awaited()


async def test_reply_huge_amount_not_understood(service):
    message = _reply('100000000', FIX_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    message.reply.assert_awaited_once_with('Не понял сумму. Пример: 900 или 5.49 $')
    service.correct.assert_not_awaited()


async def test_reply_fix_calls_correct_with_parsed_amount(service):
    service.get_record.side_effect = lambda record_id: _record(record_id=record_id)
    message = _reply('5.49 $', FIX_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    service.correct.assert_awaited_once_with(5, Decimal('5.49'), 'USD')
    args, kwargs = message.reply.await_args
    assert args == ('✏️ Сумма исправлена: 900 ₽.',)
    assert kwargs['parse_mode'] == 'HTML'
    # Кнопки — к новой записи, чтобы опечатку в исправлении можно было поправить
    assert _buttons(kwargs['reply_markup']) == ['ibill:fix:6', 'ibill:undo:6']


async def test_reply_fix_without_new_record_has_no_keyboard(service):
    service.correct.return_value = ('⚠️ Нет курса ЦБ на 22.11.2026 — попробуй ещё раз позже.', None)
    message = _reply('900', FIX_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    assert message.reply.await_args.kwargs['reply_markup'] is None


async def test_fix_success_removes_keyboard_of_original_message(service):
    service.get_record.side_effect = lambda record_id: _record(record_id=record_id)
    callback = _callback('ibill:fix:5')
    prompt = MagicMock(spec=Message)
    prompt.chat = SimpleNamespace(id=ADMIN_CHAT)
    prompt.message_id = 200
    callback.message.answer.return_value = prompt
    await _run(handlers.handle_prompt_button, callback)

    message = _reply('900', FIX_PROMPT)
    await _run(handlers.handle_prompt_reply, message)

    message.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=ADMIN_CHAT, message_id=100, reply_markup=None
    )
    assert handlers._prompt_origins == {}


async def test_fix_failure_keeps_original_keyboard_for_retry(service):
    service.correct.side_effect = ValueError('неизвестная валюта EUR')
    callback = _callback('ibill:fix:5')
    prompt = MagicMock(spec=Message)
    prompt.chat = SimpleNamespace(id=ADMIN_CHAT)
    prompt.message_id = 200
    callback.message.answer.return_value = prompt
    await _run(handlers.handle_prompt_button, callback)

    message = _reply('900', FIX_PROMPT)
    await _run(handlers.handle_prompt_reply, message)

    message.bot.edit_message_reply_markup.assert_not_awaited()
    assert handlers._prompt_origins == {(ADMIN_CHAT, 200): 100}


async def test_paid_handler_does_not_wait_for_service(api, service):
    release = asyncio.Event()

    async def slow_process(uuid, **kwargs):
        await release.wait()
        return 'failed'

    service.process_node.side_effect = slow_process
    callback = _callback(f'ibill:paid:{UUID}:{EPOCH}')

    await asyncio.wait_for(handlers.handle_paid(callback), timeout=1)

    callback.answer.assert_awaited_once_with('Отмечено ✓')
    callback.message.reply.assert_not_awaited()
    release.set()
    await _drain()
    callback.message.reply.assert_awaited_once()


async def test_reply_handler_does_not_wait_for_service(service):
    release = asyncio.Event()

    async def slow_correct(record_id, amount, currency):
        await release.wait()
        return '✏️ Сумма исправлена: 900 ₽.', None

    service.correct.side_effect = slow_correct
    message = _reply('900', FIX_PROMPT)

    await asyncio.wait_for(handlers.handle_prompt_reply(message), timeout=1)

    message.reply.assert_not_awaited()
    release.set()
    await _drain()
    message.reply.assert_awaited_once()


async def test_undo_handler_does_not_wait_for_service(service):
    release = asyncio.Event()

    async def slow_cancel(record_id):
        await release.wait()
        return '↩️ Запись отменена.'

    service.cancel.side_effect = slow_cancel
    callback = _callback('ibill:undo:5')

    await asyncio.wait_for(handlers.handle_undo(callback), timeout=1)

    callback.answer.assert_awaited_once_with()
    callback.message.reply.assert_not_awaited()
    release.set()
    await _drain()
    callback.message.reply.assert_awaited_once()


async def test_reply_uses_node_price_currency_by_default(service):
    service.get_price.return_value = PriceRow(UUID, 'NODE-1', Decimal('4.25'), 'USD', NEXT)
    message = _reply('5', FIX_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    service.correct.assert_awaited_once_with(5, Decimal('5.00'), 'USD')


async def test_reply_with_unknown_price_currency_defaults_to_rub(service):
    """Промпт для такой цены говорит «в рублях» — и ответ без знака понимается так же."""
    service.get_price.return_value = PriceRow(UUID, 'NODE-1', Decimal('4.25'), 'EUR', NEXT)
    message = _reply('900', FIX_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    service.correct.assert_awaited_once_with(5, Decimal('900.00'), 'RUB')


async def test_reply_price_records_and_attaches_keyboard(service):
    service.get_record.side_effect = [_record(status='pending'), _record(status='recorded')]
    message = _reply('850', PRICE_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    service.set_price_and_record.assert_awaited_once_with(5, Decimal('850.00'), 'RUB')
    kwargs = message.reply.await_args.kwargs
    assert kwargs['parse_mode'] == 'HTML'
    buttons = [b.callback_data for row in kwargs['reply_markup'].inline_keyboard for b in row]
    assert buttons == ['ibill:fix:5', 'ibill:undo:5']


async def test_reply_price_still_pending_has_no_keyboard(service):
    service.get_record.side_effect = [_record(status='pending'), _record(status='pending')]
    service.set_price_and_record.return_value = '⚠️ Нет курса ЦБ на 22.11.2026 — попробуй ещё раз позже.'
    message = _reply('4.25 $', PRICE_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    assert message.reply.await_args.kwargs['reply_markup'] is None


async def test_reply_service_error_replies_with_retry_text(service):
    service.correct.side_effect = ValueError('неизвестная валюта EUR')
    message = _reply('900', FIX_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    assert message.reply.await_args.args[0] == '⚠️ Не получилось: неизвестная валюта EUR. Попробуй ещё раз позже.'


async def test_non_admin_reply_denied(service, monkeypatch):
    monkeypatch.setattr(type(settings), 'is_admin', lambda self, telegram_id=None, email=None: False)
    message = _reply('900', FIX_PROMPT)

    await _run(handlers.handle_prompt_reply, message)

    service.correct.assert_not_awaited()
    message.answer.assert_awaited_once()


def _real_reply(chat_id: int, prompt_text: str | None) -> Message:
    bot_user = User(id=777, is_bot=True, first_name='bot')
    prompt = Message(
        message_id=9,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type='supergroup'),
        from_user=bot_user,
        text=prompt_text,
    )
    return Message(
        message_id=10,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type='supergroup'),
        from_user=User(id=100200300, is_bot=False, first_name='Admin'),
        text='900',
        reply_to_message=prompt,
    )


@pytest.mark.parametrize(
    ('chat_id', 'prompt', 'expected'),
    [
        (ADMIN_CHAT, FIX_PROMPT, True),
        (ADMIN_CHAT, 'Нода NODE-1 недоступна', False),
        (ADMIN_CHAT, None, False),
        (-1009999999999, FIX_PROMPT, False),
    ],
)
async def test_registered_reply_handler_only_takes_prompt_replies(chat_id, prompt, expected):
    dp = Dispatcher()
    handlers.register_handlers(dp)
    [reply_handler] = dp.message.handlers

    matched, _ = await reply_handler.check(_real_reply(chat_id, prompt))

    assert matched is expected


def test_infra_billing_handlers_registered_first():
    # app.bot в тестах не импортируется (заглушка redis) — проверяем исходник
    source = (Path(__file__).parents[2] / 'app' / 'bot.py').read_text(encoding='utf-8')
    first = source.index('.register_handlers(dp)')
    assert source.index('admin_infra_billing.register_handlers(dp)') + len('admin_infra_billing') == first
