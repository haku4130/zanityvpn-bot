import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta


_MOSCOW = ZoneInfo('Europe/Moscow')
_CENT = Decimal('0.01')
_RUB_WORDS = ('руб', 'rub', 'р')
_USD_WORDS = ('usd',)
_NUMBER_RE = re.compile(r'^\d+(?:[  ]\d{3})*(?:[.,]\d+)?$|^\d+(?:[.,]\d+)?$')


def parse_amount(text: str, default_currency: str = 'RUB') -> tuple[Decimal, str] | None:
    """Разбирает сумму из ответа админа: '900', '5.49 $', '1 195,40 ₽'."""
    value = (text or '').strip().lower()
    currency = default_currency

    if '$' in value:
        currency = 'USD'
        value = value.replace('$', '')
    elif '₽' in value:
        currency = 'RUB'
        value = value.replace('₽', '')
    else:
        for word in _USD_WORDS:
            if value.startswith(word) or value.endswith(word):
                currency = 'USD'
                value = value.removeprefix(word).removesuffix(word)
                break
        else:
            for word in _RUB_WORDS:
                if value.startswith(word) or value.endswith(word):
                    currency = 'RUB'
                    value = value.removeprefix(word).removesuffix(word)
                    break

    value = value.strip()
    if not _NUMBER_RE.match(value):
        return None

    number = re.sub(r'[  ]', '', value).replace(',', '.')
    if '.' in number and len(number.split('.')[1]) > 2:
        return None
    try:
        amount = Decimal(number).quantize(_CENT)
    except InvalidOperation:
        return None
    if amount <= 0:
        return None
    return amount, currency


def billing_months(old: datetime, new: datetime) -> int:
    return max(1, round((new - old).total_seconds() / 86400 / 30.44))


def is_payment_shift(old: datetime, new: datetime) -> bool:
    return new - old >= timedelta(days=7)


def format_rub(amount: Decimal) -> str:
    amount = amount.quantize(_CENT)
    if amount == amount.to_integral_value():
        return f'{int(amount):,}'.replace(',', ' ')
    return f'{amount:,.2f}'.replace(',', ' ').replace('.', ',')


def paid_on_for(now_utc: datetime) -> date:
    return now_utc.astimezone(_MOSCOW).date()


def add_billing_month(next_billing_at: datetime) -> datetime:
    """+1 месяц по календарю МСК: панель хранит дату как полночь МСК (21:00Z накануне)."""
    return (next_billing_at.astimezone(_MOSCOW) + relativedelta(months=1)).astimezone(UTC)
