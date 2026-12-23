import html
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.services.infra_billing.money import format_rub
from app.services.infra_billing.store import RecordRow


_MOSCOW = ZoneInfo('Europe/Moscow')

CANCELLED_TEXT = '↩️ Запись отменена. Дата оплаты в панели не менялась — поправь её там, если нужно.'
INACTIVE_TEXT = 'Запись уже не активна.'
NOT_IN_PANEL_TEXT = 'Запись в панели не найдена — удали её вручную в истории платежей.'
OLD_NOT_IN_PANEL_TEXT = 'Старую запись в панели удали вручную в истории платежей.'


def _date(value: datetime) -> str:
    return f'{value.astimezone(_MOSCOW):%d.%m.%Y}'


def _node_line(label: str, provider_name: str) -> str:
    line = f'Нода: <code>{html.escape(label)}</code>'
    if provider_name:
        line += f' ({html.escape(provider_name)})'
    return line


def _fx_part(record: RecordRow) -> str:
    if record.source_currency != 'USD' or record.fx_rate is None or record.source_amount is None:
        return ''
    rate = f'{record.fx_rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP):.2f}'.replace('.', ',')
    # source_amount — сумма платежа в валюте (за все months), из неё и посчитан итог в ₽
    return f' (${record.source_amount:.2f} × {rate} ₽, ЦБ на {record.paid_on:%d.%m})'


def recorded_text(record: RecordRow, next_billing_at: datetime, provider_name: str = '') -> str:
    return (
        '✅ <b>Оплата учтена</b>\n'
        f'{_node_line(record.label, provider_name)}\n'
        f'Сумма: <b>{format_rub(record.amount_rub)} ₽</b>{_fx_part(record)} · {record.months} мес\n'
        f'Следующая оплата: {_date(next_billing_at)}'
    )


def recorded_keyboard(record_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text='✏️ Исправить сумму', callback_data=f'ibill:fix:{record_id}'),
                InlineKeyboardButton(text='↩️ Отменить', callback_data=f'ibill:undo:{record_id}'),
            ]
        ]
    )


def no_price_text(label: str, next_billing_at: datetime, provider_name: str = '') -> str:
    return (
        '💳 <b>Оплата отмечена, но не учтена</b>\n'
        f'{_node_line(label, provider_name)}\n'
        f'Следующая оплата: {_date(next_billing_at)}\n'
        'Цена ноды не задана.'
    )


def no_price_keyboard(record_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text='💰 Задать цену', callback_data=f'ibill:price:{record_id}')]]
    )


def fx_delayed_text(label: str) -> str:
    return (
        f'⚠️ Не удалось получить курс ЦБ для оплаты <code>{html.escape(label)}</code> — запись отложена, повторю позже.'
    )


def unknown_currency_text(currency: str, label: str) -> str:
    return (
        f'⚠️ Неизвестная валюта цены <code>{html.escape(currency)}</code> у <code>{html.escape(label)}</code>'
        ' — оплата не записана, задай цену заново.'
    )


def posting_stuck_text(label: str) -> str:
    return f'⚠️ Не удалось записать оплату <code>{html.escape(label)}</code> в панель — повторяю.'


def fx_retry_text(paid_on: date) -> str:
    return f'⚠️ Нет курса ЦБ на {paid_on:%d.%m.%Y} — попробуй ещё раз позже.'


def _price(amount: Decimal, currency: str) -> str:
    if currency == 'USD':
        return f'{amount:.2f} $'
    return f'{format_rub(amount)} ₽'


def corrected_text(amount_rub: Decimal, label: str, price: Decimal, currency: str) -> str:
    return f'✏️ Сумма исправлена: {format_rub(amount_rub)} ₽. Новая цена {html.escape(label)}: {_price(price, currency)}/мес.'


_PROMPTS = {
    'fix': ('✏️ Новая сумма для', {'RUB': '900', 'USD': '5.49 (или 345 ₽, если в рублях)'}),
    'price': ('💰 Цена за месяц для', {'RUB': '850', 'USD': '4.25 (или 345 ₽, если в рублях)'}),
}
_CURRENCY_WORDS = {'RUB': 'рублях', 'USD': 'долларах'}


def prompt_text(kind: Literal['fix', 'price'], label: str, record_id: int, currency: str = 'RUB') -> str:
    """currency — в чём будет понята сумма без знака валюты (валюта цены ноды)."""
    title, examples = _PROMPTS[kind]
    currency = currency if currency in _CURRENCY_WORDS else 'RUB'
    return (
        f'{title} {html.escape(label)} · запись #{record_id}\n'
        f'Ответь на это сообщение суммой в {_CURRENCY_WORDS[currency]}: {examples[currency]}'
    )
