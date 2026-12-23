"""Покупка, докупка, выдача и снятие опции «Премиум-локация» на настоящей (in-memory) базе."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.database.models import LocationAddon, Transaction, User
from app.services.location_addon import service as loc_addon

from .conftest import GB, SQUAD, SUB_ID, USER_ID, seed


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def no_panel(monkeypatch):
    calls = {'sync': 0, 'baseline': []}

    async def fake_sync(db, subscription):
        calls['sync'] += 1
        return True

    async def fake_baseline(panel_id, moment):
        calls['baseline'].append(panel_id)
        return 5 * GB

    monkeypatch.setattr(loc_addon, 'sync_panel', fake_sync)
    monkeypatch.setattr(loc_addon, 'baseline_for', fake_baseline)
    return calls


async def test_purchase_charges_balance_and_grants_squad(db, no_panel):
    user, subscription = await seed(db, balance=20000)

    outcome = await loc_addon.purchase(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.OK
    addon = outcome.addon
    assert addon.status == loc_addon.STATUS_ACTIVE
    assert addon.traffic_limit_gb == 50 and addon.extra_gb == 0
    assert addon.baseline_bytes == 5 * GB
    assert addon.autopay is True
    assert (addon.end_date - addon.period_start) == timedelta(days=30)
    assert subscription.addon_squads == [SQUAD]
    assert subscription.connected_squads == ['default-squad']
    assert (await db.get(User, USER_ID)).balance_kopeks == 20000 - 10000
    tx = (await db.execute(select(Transaction))).scalars().all()
    assert len(tx) == 1 and abs(tx[0].amount_kopeks) == 10000
    assert no_panel['sync'] == 1 and no_panel['baseline'] == [3]


async def test_purchase_without_money_changes_nothing(db, no_panel):
    user, subscription = await seed(db, balance=5000)

    outcome = await loc_addon.purchase(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.INSUFFICIENT_FUNDS
    assert outcome.missing_kopeks == 5000
    assert (await db.execute(select(LocationAddon))).scalars().all() == []
    assert (await db.get(User, USER_ID)).balance_kopeks == 5000
    assert no_panel['sync'] == 0


@pytest.mark.parametrize(('status', 'is_trial', 'days'), [('trial', True, 3), ('expired', False, -1)])
async def test_purchase_needs_live_paid_subscription(db, status, is_trial, days):
    user, subscription = await seed(db, sub_status=status, is_trial=is_trial, days=days)

    outcome = await loc_addon.purchase(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.NOT_ACTIVE
    assert (await db.get(User, USER_ID)).balance_kopeks == 20000


async def test_second_purchase_while_running_is_refused(db):
    user, subscription = await seed(db, balance=30000)
    await loc_addon.purchase(db, user, subscription)

    outcome = await loc_addon.purchase(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.ALREADY_ACTIVE
    assert (await db.get(User, USER_ID)).balance_kopeks == 30000 - 10000


async def test_repurchase_after_expiry_reuses_row_and_resets_period(db):
    user, subscription = await seed(db, balance=30000)
    first = (await loc_addon.purchase(db, user, subscription)).addon
    first.status = loc_addon.STATUS_EXPIRED
    first.extra_gb = 20
    first.used_bytes = 40 * GB
    await db.commit()

    outcome = await loc_addon.purchase(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.OK
    assert outcome.addon.id == first.id
    assert outcome.addon.extra_gb == 0 and outcome.addon.used_bytes == 0


async def test_topup_restores_limited_addon(db, no_panel):
    user, subscription = await seed(db, balance=30000)
    addon = (await loc_addon.purchase(db, user, subscription)).addon
    addon.status = loc_addon.STATUS_LIMITED
    addon.used_bytes = 31 * GB
    addon.warned_usage = True
    subscription.addon_squads = []
    await db.commit()

    outcome = await loc_addon.buy_topup(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.OK
    assert outcome.addon.extra_gb == 20
    assert outcome.addon.status == loc_addon.STATUS_ACTIVE
    assert outcome.addon.warned_usage is False
    assert subscription.addon_squads == [SQUAD]
    assert (await db.get(User, USER_ID)).balance_kopeks == 30000 - 10000 - 5000
    assert no_panel['sync'] == 2


async def test_topup_without_running_addon_is_refused(db):
    user, subscription = await seed(db)

    outcome = await loc_addon.buy_topup(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.NOT_ACTIVE
    assert (await db.get(User, USER_ID)).balance_kopeks == 20000


async def test_refusals_leave_callers_objects_readable(db):
    # После отказа хендлер читает db_user.language и рисует экран опции синхронно:
    # протухший после rollback объект в async-сессии даёт MissingGreenlet.
    user, subscription = await seed(db, balance=12000)
    await loc_addon.purchase(db, user, subscription)

    again = await loc_addon.purchase(db, user, subscription)
    assert again.result == loc_addon.BuyResult.ALREADY_ACTIVE
    assert again.addon.status == loc_addon.STATUS_ACTIVE
    assert subscription.end_date is not None

    poor = await loc_addon.buy_topup(db, user, subscription)
    assert poor.result == loc_addon.BuyResult.INSUFFICIENT_FUNDS
    assert user.language == 'ru'
    assert poor.addon.extra_gb == 0


async def test_purchase_without_money_leaves_user_readable(db):
    user, subscription = await seed(db, balance=5000)

    outcome = await loc_addon.purchase(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.INSUFFICIENT_FUNDS
    assert user.language == 'ru'


async def test_admin_grant_and_revoke(db, no_panel):
    _, subscription = await seed(db, balance=0)

    addon = await loc_addon.admin_grant(db, subscription)
    assert addon.source == 'admin' and addon.autopay is False
    assert subscription.addon_squads == [SQUAD]
    assert (await db.get(User, USER_ID)).balance_kopeks == 0

    addon = await loc_addon.admin_revoke(db, subscription)
    assert addon.status == loc_addon.STATUS_REVOKED
    assert subscription.addon_squads == []
    assert no_panel['sync'] == 2


async def test_set_autopay(db):
    user, subscription = await seed(db)
    await loc_addon.purchase(db, user, subscription)

    addon = await loc_addon.set_autopay(db, SUB_ID, False)

    assert addon.autopay is False


@pytest.mark.parametrize('status', [loc_addon.STATUS_EXPIRED, loc_addon.STATUS_ACTIVE])
async def test_set_autopay_refused_keeps_subscription_readable(db, status):
    """Старая кнопка автопродления после конца опции: отказ без записи, экран бота читает подписку."""
    from app.handlers.subscription.location_addon import build_screen
    from app.localization.texts import get_texts

    _, subscription = await seed(db)
    now = datetime.now(UTC)
    db.add(
        LocationAddon(
            user_id=USER_ID,
            subscription_id=SUB_ID,
            status=status,
            period_start=now - timedelta(days=31),
            end_date=now - timedelta(minutes=5),
            traffic_limit_gb=50,
            autopay=True,
        )
    )
    await db.commit()

    assert await loc_addon.set_autopay(db, SUB_ID, False) is None

    build_screen(get_texts('ru'), subscription, None)
    stored = (await db.execute(select(LocationAddon.autopay))).scalar_one()
    assert stored is True


def test_grants_squad_only_while_active_and_in_time():
    now = datetime.now(UTC)
    addon = LocationAddon(status=loc_addon.STATUS_ACTIVE, end_date=now + timedelta(hours=1))
    assert loc_addon.grants_squad(addon, now)
    addon.status = loc_addon.STATUS_LIMITED
    assert not loc_addon.grants_squad(addon, now) and loc_addon.is_running(addon, now)
    addon.status = loc_addon.STATUS_ACTIVE
    addon.end_date = now - timedelta(seconds=1)
    assert not loc_addon.grants_squad(addon, now) and not loc_addon.is_running(addon, now)


NOON = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


async def _addon_row(db, *, sub_status='active', sub_end=None, **fields):
    user, subscription = await seed(db, sub_status=sub_status)
    if sub_end is not None:
        subscription.end_date = sub_end
    values = {
        'user_id': USER_ID,
        'subscription_id': SUB_ID,
        'status': loc_addon.STATUS_ACTIVE,
        'source': 'purchase',
        'period_start': NOON - timedelta(days=5),
        'end_date': NOON + timedelta(days=10),
        'traffic_limit_gb': 50,
        'extra_gb': 0,
        'baseline_bytes': 1 * GB,
        'used_bytes': 0,
        'autopay': True,
    }
    values.update(fields)
    addon = LocationAddon(**values)
    subscription.addon_squads = [SQUAD] if values['status'] == loc_addon.STATUS_ACTIVE else []
    db.add(addon)
    await db.commit()
    return user, subscription, addon


async def test_pause_freezes_remaining_from_subscription_end(db):
    _, subscription, addon = await _addon_row(db, sub_status='expired', sub_end=NOON - timedelta(hours=2))

    assert loc_addon.pause(addon, subscription, NOON) is True

    expected = int((timedelta(days=10) + timedelta(hours=2)).total_seconds())
    assert abs(addon.paused_remaining_seconds - expected) <= 1
    assert addon.paused_at == NOON - timedelta(hours=2)
    assert addon.status == loc_addon.STATUS_PAUSED
    assert loc_addon.is_paused(addon)
    assert subscription.addon_squads == []


async def test_pause_counts_from_grant_when_subscription_ended_before_it(db):
    # Админ выдал опцию к подписке, закончившейся два месяца назад: остаток — весь выданный срок.
    _, subscription, addon = await _addon_row(
        db,
        sub_status='expired',
        sub_end=NOON - timedelta(days=60),
        period_start=NOON,
        end_date=NOON + timedelta(days=30),
    )

    assert loc_addon.pause(addon, subscription, NOON) is True

    assert abs(addon.paused_remaining_seconds - 30 * 86400) <= 1
    assert addon.paused_at == NOON


async def test_pause_noop_when_addon_ends_first(db):
    _, subscription, addon = await _addon_row(
        db,
        sub_status='expired',
        sub_end=NOON - timedelta(days=1),
        end_date=NOON - timedelta(days=2),
        status=loc_addon.STATUS_EXPIRED,
    )

    assert loc_addon.pause(addon, subscription, NOON) is False
    assert addon.status == loc_addon.STATUS_EXPIRED
    assert addon.paused_at is None and addon.paused_remaining_seconds is None


async def test_resume_next_day_rebases_window(db):
    _, subscription, addon = await _addon_row(
        db,
        status=loc_addon.STATUS_PAUSED,
        paused_at=NOON - timedelta(days=3),
        paused_remaining_seconds=86400 * 20,
        used_bytes=5 * GB,
    )

    loc_addon.resume(addon, subscription, NOON)

    assert addon.used_offset_bytes == 5 * GB
    assert addon.used_bytes == 5 * GB
    assert addon.baseline_bytes == 0
    assert addon.period_start == NOON
    assert addon.end_date == NOON + timedelta(days=20)
    assert addon.status == loc_addon.STATUS_ACTIVE
    assert addon.resume_notice_pending is True
    assert addon.paused_at is None and addon.paused_remaining_seconds is None
    assert addon.reminded_expiry is False
    assert subscription.addon_squads == [SQUAD]


async def test_resume_same_day_keeps_window(db):
    _, subscription, addon = await _addon_row(
        db,
        status=loc_addon.STATUS_PAUSED,
        paused_at=NOON - timedelta(hours=1),
        paused_remaining_seconds=86400 * 20,
        used_bytes=5 * GB,
        used_offset_bytes=2 * GB,
    )
    period_start, baseline = addon.period_start, addon.baseline_bytes

    loc_addon.resume(addon, subscription, NOON)

    assert addon.period_start == period_start
    assert addon.baseline_bytes == baseline
    assert addon.used_offset_bytes == 2 * GB
    assert addon.status == loc_addon.STATUS_ACTIVE


async def test_resume_limited_and_topup_on_pause(db, no_panel):
    _, subscription, addon = await _addon_row(
        db,
        status=loc_addon.STATUS_PAUSED,
        paused_at=NOON - timedelta(days=1),
        paused_remaining_seconds=86400 * 5,
        used_bytes=50 * GB,
    )
    loc_addon.resume(addon, subscription, NOON)
    assert addon.status == loc_addon.STATUS_LIMITED
    assert subscription.addon_squads == []


async def test_topup_on_pause_keeps_status_then_resume_activates(db, no_panel):
    user, subscription, addon = await _addon_row(
        db,
        sub_status='expired',
        status=loc_addon.STATUS_PAUSED,
        paused_at=datetime.now(UTC) - timedelta(days=1),
        paused_remaining_seconds=86400 * 5,
        used_bytes=50 * GB,
    )
    balance = (await db.get(User, USER_ID)).balance_kopeks

    outcome = await loc_addon.buy_topup(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.OK
    assert outcome.addon.extra_gb == 20
    assert outcome.addon.status == loc_addon.STATUS_PAUSED
    assert (await db.get(User, USER_ID)).balance_kopeks == balance - 5000

    loc_addon.resume(outcome.addon, subscription, datetime.now(UTC))
    assert outcome.addon.status == loc_addon.STATUS_ACTIVE


async def test_purchase_refuses_while_paused(db, no_panel):
    user, subscription, addon = await _addon_row(
        db,
        status=loc_addon.STATUS_PAUSED,
        paused_at=datetime.now(UTC) - timedelta(days=1),
        paused_remaining_seconds=86400 * 5,
    )
    subscription.end_date = datetime.now(UTC) + timedelta(days=20)
    await db.commit()

    outcome = await loc_addon.purchase(db, user, subscription)

    assert outcome.result == loc_addon.BuyResult.ALREADY_ACTIVE
    assert (await db.get(User, USER_ID)).balance_kopeks == 20000
    assert outcome.addon.paused_remaining_seconds == 86400 * 5


async def test_resume_if_paused_requires_eligible_subscription(db):
    _, subscription, addon = await _addon_row(
        db,
        sub_status='expired',
        status=loc_addon.STATUS_PAUSED,
        paused_at=NOON - timedelta(days=1),
        paused_remaining_seconds=86400 * 5,
    )

    assert await loc_addon.resume_if_paused(db, subscription, NOON) is None
    assert addon.status == loc_addon.STATUS_PAUSED

    subscription.status = 'active'
    subscription.end_date = NOON + timedelta(days=30)
    resumed = await loc_addon.resume_if_paused(db, subscription, NOON)
    assert resumed is addon and addon.status == loc_addon.STATUS_ACTIVE


async def test_start_period_clears_pause_fields(db):
    _, _, addon = await _addon_row(
        db,
        status=loc_addon.STATUS_PAUSED,
        paused_at=NOON,
        paused_remaining_seconds=100,
        used_offset_bytes=3 * GB,
        resume_notice_pending=True,
    )

    loc_addon.start_period(addon, now=NOON, baseline=0, source='purchase')

    assert addon.paused_at is None and addon.paused_remaining_seconds is None
    assert addon.used_offset_bytes == 0 and addon.resume_notice_pending is False
    assert addon.status == loc_addon.STATUS_ACTIVE


def test_used_total_adds_offset():
    addon = LocationAddon(used_offset_bytes=3 * GB)
    assert loc_addon.used_total(addon, 2 * GB) == 5 * GB
    assert loc_addon.used_total(addon, -1) == 3 * GB


async def test_pause_and_resume_accept_naive_now(db):
    _, subscription, addon = await _addon_row(db, sub_status='expired', sub_end=NOON - timedelta(hours=2))
    naive = NOON.replace(tzinfo=None)

    assert loc_addon.pause(addon, subscription, naive) is True
    assert addon.paused_at == NOON - timedelta(hours=2)

    subscription.status = 'active'
    subscription.end_date = NOON + timedelta(days=30)
    loc_addon.resume(addon, subscription, naive + timedelta(days=1))

    assert addon.status == loc_addon.STATUS_ACTIVE
    assert addon.end_date == NOON + timedelta(days=1, hours=2) + timedelta(days=10)
