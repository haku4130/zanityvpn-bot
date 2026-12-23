"""Продление подписки снимает паузу опции «Премиум-локация» в той же транзакции, до синка в панель.

Настоящие ``extend_subscription``/``reactivate_subscription`` на in-memory SQLite.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.database.crud.subscription import extend_subscription, reactivate_subscription
from app.database.models import LocationAddon, SubscriptionStatus
from app.services.location_addon import service as loc_addon

from .conftest import GB, SQUAD, SUB_ID, seed


pytestmark = pytest.mark.asyncio


async def _paused_addon(db, *, sub_status: str, sub_end: datetime) -> tuple:
    user, subscription = await seed(db, sub_status=sub_status)
    subscription.end_date = sub_end
    now = datetime.now(UTC)
    addon = LocationAddon(
        user_id=user.id,
        subscription_id=subscription.id,
        status=loc_addon.STATUS_PAUSED,
        source='purchase',
        period_start=now - timedelta(days=10),
        end_date=now + timedelta(days=17),
        traffic_limit_gb=50,
        extra_gb=0,
        baseline_bytes=1 * GB,
        used_bytes=5 * GB,
        paused_at=now - timedelta(days=3),
        paused_remaining_seconds=86400 * 20,
    )
    subscription.addon_squads = []
    db.add(addon)
    await db.commit()
    return subscription, addon


async def test_extend_resumes_paused_addon_before_commit(db):
    now = datetime.now(UTC)
    subscription, addon = await _paused_addon(
        db, sub_status=SubscriptionStatus.EXPIRED.value, sub_end=now - timedelta(days=3)
    )

    await extend_subscription(db, subscription, 30, commit=False)

    assert subscription.status == SubscriptionStatus.ACTIVE.value
    assert subscription.addon_squads == [SQUAD]
    assert addon.status == loc_addon.STATUS_ACTIVE
    assert abs((addon.end_date - (now + timedelta(days=20))).total_seconds()) < 60
    assert addon.resume_notice_pending is True
    assert addon.paused_at is None and addon.paused_remaining_seconds is None


async def test_reactivate_resumes_paused_addon(db):
    now = datetime.now(UTC)
    subscription, addon = await _paused_addon(
        db, sub_status=SubscriptionStatus.DISABLED.value, sub_end=now + timedelta(days=10)
    )

    await reactivate_subscription(db, subscription)

    stored = await db.get(LocationAddon, addon.id)
    assert subscription.status == SubscriptionStatus.ACTIVE.value
    assert stored.status == loc_addon.STATUS_ACTIVE
    assert subscription.addon_squads == [SQUAD]


async def test_extend_active_addon_untouched(db):
    now = datetime.now(UTC)
    user, subscription = await seed(db, sub_status=SubscriptionStatus.EXPIRED.value)
    subscription.end_date = now - timedelta(minutes=5)
    addon = LocationAddon(
        user_id=user.id,
        subscription_id=subscription.id,
        status=loc_addon.STATUS_ACTIVE,
        source='purchase',
        period_start=now - timedelta(days=5),
        end_date=now + timedelta(days=10),
        traffic_limit_gb=50,
        extra_gb=0,
        baseline_bytes=1 * GB,
        used_bytes=3 * GB,
    )
    subscription.addon_squads = [SQUAD]
    db.add(addon)
    await db.commit()
    fields = ('status', 'period_start', 'end_date', 'baseline_bytes', 'used_offset_bytes', 'resume_notice_pending')
    before = {name: getattr(addon, name) for name in fields}

    await extend_subscription(db, subscription, 30)

    stored = await db.get(LocationAddon, addon.id)
    assert {name: getattr(stored, name) for name in fields} == before
    assert subscription.addon_squads == [SQUAD]


async def test_extend_survives_addon_error(db, monkeypatch):
    now = datetime.now(UTC)
    subscription, _ = await _paused_addon(
        db, sub_status=SubscriptionStatus.EXPIRED.value, sub_end=now - timedelta(days=3)
    )

    calls = []

    async def boom(*args, **kwargs):
        calls.append(args)
        raise RuntimeError('addon broken')

    monkeypatch.setattr(loc_addon, 'resume_if_paused', boom)

    await extend_subscription(db, subscription, 30)

    assert subscription.status == SubscriptionStatus.ACTIVE.value
    assert subscription.end_date > now + timedelta(days=29)
    assert len(calls) == 1


async def test_extend_skips_addon_when_feature_disabled(db, monkeypatch):
    now = datetime.now(UTC)
    subscription, addon = await _paused_addon(
        db, sub_status=SubscriptionStatus.EXPIRED.value, sub_end=now - timedelta(days=3)
    )
    monkeypatch.setattr(settings, 'LOCATION_ADDON_ENABLED', False)

    await extend_subscription(db, subscription, 30, commit=False)

    assert addon.status == loc_addon.STATUS_PAUSED
    assert subscription.addon_squads == []


async def test_extend_survives_sql_error_inside_addon_code(db, monkeypatch):
    from sqlalchemy import select, text

    from app.database.models import Subscription

    now = datetime.now(UTC)
    subscription, addon = await _paused_addon(
        db, sub_status=SubscriptionStatus.EXPIRED.value, sub_end=now - timedelta(days=3)
    )
    real_resume = loc_addon.resume_if_paused

    async def half_applied(db_, subscription_, *args, **kwargs):
        # Снятие паузы успело записаться, потом SQL упал (как дедлок или таймаут).
        await real_resume(db_, subscription_, *args, **kwargs)
        await db_.flush()
        await db_.execute(text('SELECT * FROM no_such_table'))

    monkeypatch.setattr(loc_addon, 'resume_if_paused', half_applied)

    await extend_subscription(db, subscription, 30, commit=True)

    assert subscription.status == SubscriptionStatus.ACTIVE.value
    assert subscription.end_date > now + timedelta(days=29)
    assert subscription.addon_squads == []
    db.expire_all()
    stored = (await db.execute(select(Subscription).where(Subscription.id == SUB_ID))).scalar_one()
    assert stored.status == SubscriptionStatus.ACTIVE.value
    assert stored.end_date.replace(tzinfo=UTC) > now + timedelta(days=29)
    assert stored.addon_squads == []
    assert (await loc_addon.get_addon(db, SUB_ID)).status == loc_addon.STATUS_PAUSED


async def test_extend_without_commit_keeps_subscription_usable_after_addon_sql_error(db, monkeypatch):
    from sqlalchemy import text

    now = datetime.now(UTC)
    subscription, _ = await _paused_addon(
        db, sub_status=SubscriptionStatus.EXPIRED.value, sub_end=now - timedelta(days=3)
    )
    await db.refresh(subscription, ['user'])
    real_resume = loc_addon.resume_if_paused

    async def half_applied(db_, subscription_, *args, **kwargs):
        await real_resume(db_, subscription_, *args, **kwargs)
        await db_.flush()
        await db_.execute(text('SELECT * FROM no_such_table'))

    monkeypatch.setattr(loc_addon, 'resume_if_paused', half_applied)

    await extend_subscription(db, subscription, 30, commit=False)

    # Вызывающий держит свою транзакцию и читает подписку дальше, в том числе загруженные связи.
    assert subscription.status == SubscriptionStatus.ACTIVE.value
    assert subscription.addon_squads == []
    assert subscription.user.id == subscription.user_id
    await db.commit()
