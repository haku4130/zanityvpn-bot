"""Кнопки и ответы автоучёта оплат серверов в админ-чате."""

import asyncio
import html
from collections.abc import Coroutine
from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog
from aiogram import Bot, Dispatcher, F, types

from app.services.admin_notification_service import AdminNotificationService, NotificationCategory
from app.services.infra_billing import messages
from app.services.infra_billing.admin_chat import is_infra_billing_admin_chat_event, prompt_record_id
from app.services.infra_billing.autorecord_service import infra_billing_autorecord_service
from app.services.infra_billing.money import add_billing_month, parse_amount
from app.services.infra_billing.store import PriceRow
from app.services.remnawave_service import remnawave_service
from app.utils.decorators import admin_required, error_handler


logger = structlog.get_logger(__name__)

STALE_TEXT = 'Уже отмечено: дата оплаты в панели изменилась.'
MARKED_TEXT = 'Отмечено ✓'
NOT_UNDERSTOOD_TEXT = 'Не понял сумму. Пример: 900 или 5.49 $'
_OUTCOME_TEXTS = {
    'failed': '⚠️ Дату перенёс, но оплату в панель записать не удалось — повторю автоматически.',
    'deferred': '⏳ Дату перенёс, запись оплаты отложена (нет курса ЦБ или неизвестная валюта цены) — сообщу.',
    'noop': (
        'ℹ️ Дату перенёс, но оплата не записана: сдвиг не распознан как оплата. Проверь историю платежей в панели.'
    ),
}
_PROMPT_STATUSES = {'fix': 'recorded', 'price': 'pending'}
# Numeric(12, 2) в БД
_MAX_AMOUNT = Decimal(100000000)

# Проверка даты и PATCH — без гонки двух одновременных нажатий
_paid_lock = asyncio.Lock()
# Вызовы сервиса ждут его lock (тик может идти минуты) — в фоне, чтобы не занимать воркеры апдейтов
_background_tasks: set[asyncio.Task] = set()
# Промпт → сообщение с кнопками, на котором его вызвали: после успеха снять там кнопки (в памяти, до рестарта)
_prompt_origins: dict[tuple[int, int], int] = {}
_MAX_PROMPT_ORIGINS = 200


def _failure_text(error: Exception, *, escape: bool = True) -> str:
    detail = (str(error).strip() or type(error).__name__)[:120]
    return f'⚠️ Не получилось: {html.escape(detail) if escape else detail}. Попробуй ещё раз позже.'


def _default_currency(price: PriceRow | None) -> str:
    """Валюта суммы без знака: валюта цены ноды; без цены (или с неизвестной валютой) — рубли."""
    currency = (price.currency or '').upper() if price else ''
    return currency if currency in ('RUB', 'USD') else 'RUB'


def _record_id(data: str | None) -> int | None:
    try:
        return int((data or '').rsplit(':', 1)[1])
    except (IndexError, ValueError):
        return None


def _on_background_done(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.error('Автоучёт оплат: сбой фоновой обработки кнопки', error=task.exception())


def _run_in_background(coro: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_on_background_done)


def _remember_prompt_origin(prompt: types.Message | None, origin_message_id: int) -> None:
    if not isinstance(prompt, types.Message):
        return
    if len(_prompt_origins) >= _MAX_PROMPT_ORIGINS:
        _prompt_origins.pop(next(iter(_prompt_origins)))
    _prompt_origins[(prompt.chat.id, prompt.message_id)] = origin_message_id


def _prompt_key(reply: types.Message) -> tuple[int, int]:
    return reply.chat.id, reply.reply_to_message.message_id


async def _drop_keyboard(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except Exception as error:
        logger.warning('Автоучёт оплат: не удалось убрать кнопки у сообщения', message_id=message_id, error=str(error))


async def _send(
    message: types.MaybeInaccessibleMessage,
    bot: Bot,
    text: str,
    reply_markup: types.InlineKeyboardMarkup | types.ForceReply | None = None,
    *,
    as_reply: bool = False,
) -> types.Message | None:
    """В тот же чат и топик. У недоступного сообщения (старше 48 ч) топик не известен — шлём в топик инфраструктуры."""
    if isinstance(message, types.Message):
        send = message.reply if as_reply else message.answer
        return await send(text, parse_mode='HTML', reply_markup=reply_markup)
    thread_id = AdminNotificationService(bot).resolve_topic_id(NotificationCategory.INFRASTRUCTURE)
    return await bot.send_message(
        message.chat.id, text, parse_mode='HTML', reply_markup=reply_markup, message_thread_id=thread_id
    )


async def _process_paid(
    message: types.MaybeInaccessibleMessage, bot: Bot, uuid: str, next_billing_at: datetime
) -> None:
    try:
        outcome = await infra_billing_autorecord_service.process_node(uuid, paid_next_billing_at=next_billing_at)
    except Exception as error:
        logger.error('Автоучёт оплат: ошибка обработки ноды после «Оплатил»', billing_node=uuid, error=error)
        outcome = 'failed'
    if outcome in _OUTCOME_TEXTS:
        await _send(message, bot, _OUTCOME_TEXTS[outcome], as_reply=True)


@admin_required
@error_handler
async def handle_paid(callback: types.CallbackQuery) -> None:
    try:
        _, _, uuid, epoch_text = (callback.data or '').split(':', 3)
        epoch = int(epoch_text)
    except ValueError:
        await callback.answer()
        return

    try:
        async with _paid_lock, remnawave_service.get_api_client() as api:
            node = next((n for n in await api.get_infra_billing_nodes() if n.uuid == uuid), None)
            stale = node is None or int(node.next_billing_at.timestamp()) != epoch
            if not stale:
                # Без строки состояния сдвиг не распознать: запомнить дату до переноса
                await infra_billing_autorecord_service.ensure_tracked(node)
                next_billing_at = add_billing_month(node.next_billing_at)
                await api.update_infra_billing_nodes_date([uuid], next_billing_at)
    except Exception as error:
        logger.error('Автоучёт оплат: не удалось перенести дату оплаты', billing_node=uuid, error=error, exc_info=True)
        await callback.answer(_failure_text(error, escape=False), show_alert=True)
        return

    if stale:
        await callback.answer(STALE_TEXT, show_alert=True)
        return

    logger.info('Автоучёт оплат: дата оплаты перенесена из админ-чата', billing_node=uuid, admin=callback.from_user.id)
    await _drop_keyboard(callback.bot, callback.message.chat.id, callback.message.message_id)
    await callback.answer(MARKED_TEXT)
    _run_in_background(_process_paid(callback.message, callback.bot, uuid, next_billing_at))


async def _undo(message: types.MaybeInaccessibleMessage, bot: Bot, record_id: int) -> None:
    try:
        text = await infra_billing_autorecord_service.cancel(record_id)
    except Exception as error:
        logger.error('Автоучёт оплат: не удалось отменить запись', record_id=record_id, error=error, exc_info=True)
        await _send(message, bot, _failure_text(error), as_reply=True)
        return
    # Запись уже не активна (отменена сейчас или раньше) — кнопки под сообщением больше не нужны
    await _drop_keyboard(bot, message.chat.id, message.message_id)
    await _send(message, bot, text, as_reply=True)


@admin_required
@error_handler
async def handle_undo(callback: types.CallbackQuery) -> None:
    record_id = _record_id(callback.data)
    await callback.answer()
    if record_id is not None:
        _run_in_background(_undo(callback.message, callback.bot, record_id))


@admin_required
@error_handler
async def handle_prompt_button(callback: types.CallbackQuery) -> None:
    kind = (callback.data or '').split(':')[1]
    record_id = _record_id(callback.data)
    record = await infra_billing_autorecord_service.get_record(record_id) if record_id is not None else None
    if record is None or record.status != _PROMPT_STATUSES[kind]:
        await callback.answer(messages.INACTIVE_TEXT, show_alert=True)
        return
    price = await infra_billing_autorecord_service.get_price(record.billing_node_uuid)
    # Не selective: у промпта нет адресата (ни упоминания, ни reply на сообщение админа)
    prompt = await _send(
        callback.message,
        callback.bot,
        messages.prompt_text(kind, record.label, record.id, _default_currency(price)),
        types.ForceReply(selective=False),
    )
    _remember_prompt_origin(prompt, callback.message.message_id)
    await callback.answer()


async def _apply_reply(message: types.Message, kind: str, record_id: int, amount: Decimal, currency: str) -> None:
    keyboard = None
    done = False
    shown_id: int | None = None
    try:
        if kind == 'fix':
            text, shown_id = await infra_billing_autorecord_service.correct(record_id, amount, currency)
            done = shown_id is not None
        else:
            text = await infra_billing_autorecord_service.set_price_and_record(record_id, amount, currency)
            shown_id = record_id
    except Exception as error:
        logger.error(
            'Автоучёт оплат: не удалось применить ответ админа', record_id=record_id, error=error, exc_info=True
        )
        text = _failure_text(error)
    if shown_id is not None:
        try:
            shown = await infra_billing_autorecord_service.get_record(shown_id)
        except Exception as error:
            logger.warning(
                'Автоучёт оплат: не удалось прочитать запись для кнопок', record_id=shown_id, error=str(error)
            )
            shown = None
        if shown is not None and shown.status == 'recorded':
            keyboard = messages.recorded_keyboard(shown.id)
            done = True
    # Источник забываем только после успеха: на неудачу админ может ответить на тот же промпт ещё раз
    origin_message_id = _prompt_origins.pop(_prompt_key(message), None) if done else None
    if origin_message_id is not None:
        await _drop_keyboard(message.bot, message.chat.id, origin_message_id)
    await message.reply(text, parse_mode='HTML', reply_markup=keyboard)


@admin_required
@error_handler
async def handle_prompt_reply(message: types.Message) -> None:
    record_id = prompt_record_id(message)
    if record_id is None:
        return
    prompt = message.reply_to_message.text or ''
    if prompt.startswith('✏️'):
        kind = 'fix'
    elif prompt.startswith('💰'):
        kind = 'price'
    else:
        return

    record = await infra_billing_autorecord_service.get_record(record_id)
    if record is None:
        await message.reply(messages.INACTIVE_TEXT)
        return
    price = await infra_billing_autorecord_service.get_price(record.billing_node_uuid)
    parsed = parse_amount(message.text or '', default_currency=_default_currency(price))
    if parsed is None or parsed[0] >= _MAX_AMOUNT:
        await message.reply(NOT_UNDERSTOOD_TEXT)
        return
    amount, currency = parsed
    _run_in_background(_apply_reply(message, kind, record_id, amount, currency))


def register_handlers(dp: Dispatcher) -> None:
    dp.callback_query.register(handle_paid, F.data.startswith('ibill:paid:'))
    dp.callback_query.register(handle_undo, F.data.startswith('ibill:undo:'))
    dp.callback_query.register(
        handle_prompt_button, F.data.startswith('ibill:fix:') | F.data.startswith('ibill:price:')
    )
    # Чат проверяется при каждом апдейте: ADMIN_NOTIFICATIONS_CHAT_ID меняется без рестарта
    dp.message.register(handle_prompt_reply, F.reply_to_message, is_infra_billing_admin_chat_event)
