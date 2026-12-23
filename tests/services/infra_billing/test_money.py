from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.infra_billing.money import (
    add_billing_month,
    billing_months,
    format_rub,
    is_payment_shift,
    paid_on_for,
    parse_amount,
)


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('900', (Decimal('900.00'), 'RUB')),
        ('900 ₽', (Decimal('900.00'), 'RUB')),
        ('900руб', (Decimal('900.00'), 'RUB')),
        ('900 р', (Decimal('900.00'), 'RUB')),
        ('900 RUB', (Decimal('900.00'), 'RUB')),
        ('5.49 $', (Decimal('5.49'), 'USD')),
        ('$5.49', (Decimal('5.49'), 'USD')),
        ('5,49 usd', (Decimal('5.49'), 'USD')),
        ('USD 5,49', (Decimal('5.49'), 'USD')),
        ('1 195,40', (Decimal('1195.40'), 'RUB')),
        ('1 195,40 ₽', (Decimal('1195.40'), 'RUB')),
        ('  900  ', (Decimal('900.00'), 'RUB')),
    ],
)
def test_parse_amount_ok(text, expected):
    assert parse_amount(text) == expected


def test_parse_amount_default_currency():
    assert parse_amount('5', 'USD') == (Decimal('5.00'), 'USD')


@pytest.mark.parametrize('text', ['abc', '', '0', '-5', '0,00', '1.234', '$', '12abc', '1,2,3'])
def test_parse_amount_invalid(text):
    assert parse_amount(text) is None


def test_billing_months():
    nov24 = datetime(2026, 11, 24, tzinfo=UTC)
    assert billing_months(nov24, datetime(2026, 12, 24, tzinfo=UTC)) == 1
    assert billing_months(nov24, datetime(2027, 2, 24, tzinfo=UTC)) == 3
    assert billing_months(nov24, datetime(2026, 12, 1, tzinfo=UTC)) == 1


def test_is_payment_shift():
    old = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)
    assert is_payment_shift(old, old.replace(hour=21)) is False
    assert is_payment_shift(old, old + timedelta(days=6, hours=23)) is False
    assert is_payment_shift(old, old + timedelta(days=7)) is True
    assert is_payment_shift(old, old - timedelta(days=30)) is False


def test_format_rub():
    assert format_rub(Decimal('1195.4')) == '1 195,40'
    assert format_rub(Decimal(850)) == '850'
    assert format_rub(Decimal('850.00')) == '850'
    assert format_rub(Decimal('0.5')) == '0,50'


def test_paid_on_for():
    assert paid_on_for(datetime(2026, 11, 22, 22, 30, tzinfo=UTC)) == date(2026, 11, 23)
    assert paid_on_for(datetime(2026, 11, 22, 10, 0, tzinfo=UTC)) == date(2026, 11, 22)


@pytest.mark.parametrize(
    ('current', 'expected'),
    [
        # Панель хранит дату как полночь МСК (21:00Z накануне): месяц считается по московскому календарю
        (datetime(2027, 1, 30, 21, 0, tzinfo=UTC), datetime(2027, 2, 27, 21, 0, tzinfo=UTC)),
        (datetime(2027, 3, 30, 21, 0, tzinfo=UTC), datetime(2027, 4, 29, 21, 0, tzinfo=UTC)),
        (datetime(2026, 11, 24, 1, 0, tzinfo=UTC), datetime(2026, 12, 24, 1, 0, tzinfo=UTC)),
    ],
)
def test_add_billing_month_in_moscow(current, expected):
    result = add_billing_month(current)

    assert result == expected
    assert result.tzinfo is UTC
