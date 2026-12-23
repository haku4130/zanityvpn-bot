"""Повторный /start удалённого пользователя не трогает его деньги: баланс и транзакции."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import User as TgUser

from app.database.models import UserStatus
from app.handlers import start


def _deleted_user(balance_kopeks=20100):
    return SimpleNamespace(
        id=100,
        telegram_id=100200301,
        status=UserStatus.DELETED.value,
        balance_kopeks=balance_kopeks,
        username='old',
        first_name='Old',
        last_name=None,
        language='ru',
        referred_by_id=5,
        has_had_paid_subscription=True,
        remnawave_id='rw',
        referral_code='OLD',
        subscriptions=[],
        updated_at=None,
        last_activity=None,
    )


def _tg_user():
    return TgUser(id=100200301, is_bot=False, first_name='Анна', last_name='Тестова', username='new_name')


def test_reactivation_keeps_balance():
    user = _deleted_user()

    start._reactivate_deleted_user(user, _tg_user(), language='en', referrer_id=None)

    assert user.balance_kopeks == 20100
    assert user.status == UserStatus.ACTIVE.value
    assert user.username == 'new_name'
    assert user.first_name == 'Анна'
    assert user.language == 'en'
    assert user.referred_by_id is None
    assert user.last_activity is not None


def test_reactivation_ignores_self_referral():
    user = _deleted_user()

    start._reactivate_deleted_user(user, _tg_user(), language='ru', referrer_id=user.id)

    assert user.referred_by_id is None


def test_reactivation_sets_foreign_referrer():
    user = _deleted_user()

    start._reactivate_deleted_user(user, _tg_user(), language='ru', referrer_id=42)

    assert user.referred_by_id == 42


@pytest.mark.asyncio
async def test_preparation_keeps_money_history(monkeypatch):
    user = _deleted_user()
    user.subscriptions = [SimpleNamespace(id=63)]
    db = MagicMock()
    db.execute = AsyncMock()
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    monkeypatch.setattr(start, 'decrement_subscription_server_counts', AsyncMock())

    async def _referral_code(_db, _telegram_id):
        return 'NEW'

    monkeypatch.setattr('app.utils.user_utils.generate_unique_referral_code', _referral_code)

    await start._prepare_deleted_user_for_reregistration(db, user, _tg_user())

    touched_tables = set()
    for call in db.execute.await_args_list:
        statement = call.args[0]
        table = getattr(statement, 'table', None)
        if table is not None:
            touched_tables.add(table.name)
    assert 'transactions' not in touched_tables
    assert not any(name.endswith('_payments') for name in touched_tables)
    assert user.balance_kopeks == 20100
    assert user.status == UserStatus.DELETED.value
    db.rollback.assert_not_awaited()
    db.commit.assert_awaited_once()
