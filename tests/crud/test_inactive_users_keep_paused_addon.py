"""Автоудаление неактивных не трогает людей с платной опцией на паузе."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.database.crud.user import get_inactive_users
from app.database.models import Base, LocationAddon, Subscription, User
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)
OLD = timedelta(days=200)


def _user(user_id: int) -> User:
    return User(
        id=user_id,
        telegram_id=1000 + user_id,
        first_name='U',
        language='ru',
        status='active',
        last_activity=datetime.now(UTC) - OLD,
    )


def _subscription(user_id: int) -> Subscription:
    now = datetime.now(UTC)
    return Subscription(
        id=user_id * 10,
        remnawave_short_id=f'sub{user_id}',
        user_id=user_id,
        status='expired',
        is_trial=False,
        start_date=now - OLD - timedelta(days=30),
        end_date=now - OLD,
        traffic_limit_gb=50,
        traffic_used_gb=0.0,
        device_limit=3,
        connected_squads=['squad-1'],
    )


def _addon(user_id: int, status: str) -> LocationAddon:
    now = datetime.now(UTC)
    return LocationAddon(
        user_id=user_id,
        subscription_id=user_id * 10,
        status=status,
        period_start=now - OLD,
        end_date=now + timedelta(days=10),
    )


async def _inactive_ids(monkeypatch, addons: dict[int, str]) -> set[int]:
    async with memory_session(monkeypatch, TABLES) as db:
        for uid in (1, 2, 3):
            db.add(_user(uid))
            db.add(_subscription(uid))
        await db.commit()
        for uid, status in addons.items():
            db.add(_addon(uid, status))
        await db.commit()
        return {u.id for u in await get_inactive_users(db, months=3)}


async def test_plain_inactive_user_is_listed(monkeypatch):
    assert await _inactive_ids(monkeypatch, {}) == {1, 2, 3}


async def test_user_with_paused_addon_is_kept(monkeypatch):
    assert await _inactive_ids(monkeypatch, {2: 'paused'}) == {1, 3}


async def test_user_with_expired_addon_is_listed(monkeypatch):
    assert await _inactive_ids(monkeypatch, {2: 'expired'}) == {1, 2, 3}
