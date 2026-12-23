"""Фоновый учёт: предупреждение, снятие на лимите, продление, окончание, напоминание, пауза."""

import contextlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.database.models import LocationAddon, Subscription, User
from app.services.location_addon import service as loc_addon
from app.services.location_addon.usage_service import LocationAddonUsageService

from .conftest import GB, PANEL_ID, SQUAD, SUB_ID, USER_ID, seed


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def no_baseline(monkeypatch):
    async def fake_baseline(panel_id, moment):
        return 2 * GB

    monkeypatch.setattr(loc_addon, 'baseline_for', fake_baseline)


async def _with_addon(db, *, balance=20000, used=0, status=loc_addon.STATUS_ACTIVE, end_in=timedelta(days=10), **kw):
    user, subscription = await seed(db, balance=balance)
    now = datetime.now(UTC)
    addon = LocationAddon(
        user_id=USER_ID,
        subscription_id=SUB_ID,
        status=status,
        source='purchase',
        period_start=now - timedelta(days=5),
        end_date=now + end_in,
        traffic_limit_gb=50,
        extra_gb=0,
        baseline_bytes=1 * GB,
        used_bytes=used,
        autopay=kw.pop('autopay', True),
        warned_usage=kw.pop('warned_usage', False),
        reminded_expiry=kw.pop('reminded_expiry', False),
        **kw,
    )
    subscription.addon_squads = [SQUAD] if status == loc_addon.STATUS_ACTIVE else []
    db.add(addon)
    await db.commit()
    return user, subscription, addon


def _service(db, usage_total: int | None):
    @contextlib.asynccontextmanager
    async def factory():
        yield db

    async def fetch(start, end):
        if usage_total is None:
            raise RuntimeError('panel down')
        return {PANEL_ID: usage_total}

    synced = []

    async def sync(session, subscription):
        synced.append(list(subscription.addon_squads or []))
        return True

    service = LocationAddonUsageService(session_factory=factory, usage_fetcher=fetch, panel_sync=sync)
    bot = AsyncMock()
    service.set_bot(bot)
    return service, bot, synced


async def _reload(db):
    db.expire_all()
    addon = (await db.execute(select(LocationAddon))).scalar_one()
    subscription = await db.get(Subscription, SUB_ID)
    user = await db.get(User, USER_ID)
    return addon, subscription, user


async def test_usage_is_counted_from_baseline_and_warns_once(db):
    await _with_addon(db)
    service, bot, synced = _service(db, usage_total=1 * GB + 42 * GB)

    stats = await service.tick()
    addon, subscription, _ = await _reload(db)

    assert addon.used_bytes == 42 * GB
    assert addon.warned_usage is True and addon.status == loc_addon.STATUS_ACTIVE
    assert stats['warned'] == 1
    assert bot.send_message.await_count == 1
    assert synced == []

    await service.tick()
    assert bot.send_message.await_count == 1


async def test_limit_removes_squad_and_syncs_panel(db):
    await _with_addon(db, warned_usage=True)
    service, bot, synced = _service(db, usage_total=1 * GB + 50 * GB)

    stats = await service.tick()
    addon, subscription, _ = await _reload(db)

    assert addon.status == loc_addon.STATUS_LIMITED
    assert subscription.addon_squads == []
    assert synced == [[]]
    assert stats['limited'] == 1
    assert 'ГБ премиум-локации закончились' in bot.send_message.await_args.kwargs['text']


async def test_panel_outage_keeps_last_known_usage(db):
    await _with_addon(db, used=3 * GB)
    service, bot, _ = _service(db, usage_total=None)

    stats = await service.tick()
    addon, subscription, _ = await _reload(db)

    assert addon.used_bytes == 3 * GB and addon.status == loc_addon.STATUS_ACTIVE
    assert subscription.addon_squads == [SQUAD]
    assert stats['checked'] == 1
    bot.send_message.assert_not_awaited()


async def test_period_end_renews_from_balance(db):
    await _with_addon(db, balance=20000, status=loc_addon.STATUS_LIMITED, used=51 * GB, end_in=timedelta(seconds=-5))
    service, bot, synced = _service(db, usage_total=40 * GB)

    stats = await service.tick()
    addon, subscription, user = await _reload(db)

    assert stats['renewed'] == 1
    assert addon.status == loc_addon.STATUS_ACTIVE and addon.used_bytes == 0
    assert addon.baseline_bytes == 2 * GB
    assert addon.end_date.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(days=29)
    assert user.balance_kopeks == 20000 - 10000
    assert subscription.addon_squads == [SQUAD]
    assert synced == [[SQUAD]]
    assert 'продлена' in bot.send_message.await_args.kwargs['text']


@pytest.mark.parametrize(('balance', 'autopay'), [(100, True), (20000, False)])
async def test_period_end_without_renewal_expires(db, balance, autopay):
    await _with_addon(db, balance=balance, autopay=autopay, end_in=timedelta(seconds=-5))
    service, bot, synced = _service(db, usage_total=5 * GB)

    stats = await service.tick()
    addon, subscription, user = await _reload(db)

    assert stats['expired'] == 1
    assert addon.status == loc_addon.STATUS_EXPIRED
    assert subscription.addon_squads == []
    assert synced == [[]]
    assert user.balance_kopeks == balance


async def test_reminds_a_day_before_when_balance_is_short(db):
    await _with_addon(db, balance=100, end_in=timedelta(hours=10))
    service, bot, _ = _service(db, usage_total=1 * GB)

    stats = await service.tick()
    addon, _, _ = await _reload(db)

    assert stats['reminded'] == 1 and addon.reminded_expiry is True
    assert 'пополните баланс' in bot.send_message.await_args.kwargs['text']

    await service.tick()
    assert bot.send_message.await_count == 1


async def test_no_reminder_when_autopay_will_succeed(db):
    await _with_addon(db, balance=20000, end_in=timedelta(hours=10))
    service, bot, _ = _service(db, usage_total=1 * GB)

    await service.tick()
    addon, _, _ = await _reload(db)

    assert addon.reminded_expiry is True
    bot.send_message.assert_not_awaited()


def _approx(actual: int, expected: timedelta) -> bool:
    return abs(actual - int(expected.total_seconds())) <= 60


def _buttons(bot) -> list[str]:
    markup = bot.send_message.await_args.kwargs['reply_markup']
    return [b.callback_data for row in markup.inline_keyboard for b in row]


async def _set_subscription(db, subscription, *, status: str, end_in: timedelta) -> None:
    subscription.status = status
    subscription.end_date = datetime.now(UTC) + end_in
    await db.commit()


async def test_expired_subscription_pauses_addon(db):
    _, subscription, _ = await _with_addon(db)
    await _set_subscription(db, subscription, status='expired', end_in=-timedelta(hours=1))
    service, bot, synced = _service(db, usage_total=4 * GB)

    stats = await service.tick()
    addon, subscription, _ = await _reload(db)

    assert stats['paused'] == 1
    assert addon.status == loc_addon.STATUS_PAUSED
    assert addon.used_bytes == 3 * GB
    assert _approx(addon.paused_remaining_seconds, timedelta(days=10, hours=1))
    assert subscription.addon_squads == []
    assert synced == [[]]
    assert bot.send_message.await_count == 1
    assert 'на паузе' in bot.send_message.await_args.kwargs['text']
    assert _buttons(bot) == ['subscription_extend']


async def test_disabled_subscription_pauses_with_remaining_from_now(db):
    _, subscription, _ = await _with_addon(db)
    await _set_subscription(db, subscription, status='disabled', end_in=timedelta(days=60))
    service, _, _ = _service(db, usage_total=1 * GB)

    stats = await service.tick()
    addon, _, _ = await _reload(db)

    assert stats['paused'] == 1
    assert addon.status == loc_addon.STATUS_PAUSED
    assert _approx(addon.paused_remaining_seconds, timedelta(days=10))


async def test_paused_addon_stays_while_subscription_inactive(db):
    _, subscription, _ = await _with_addon(db, balance=20000)
    await _set_subscription(db, subscription, status='expired', end_in=-timedelta(hours=1))
    service, bot, synced = _service(db, usage_total=1 * GB)
    await service.tick()
    addon, _, _ = await _reload(db)
    remaining = addon.paused_remaining_seconds

    # Срок опции давно прошёл: на паузе это не повод списывать или выключать
    service._clock = lambda: datetime.now(UTC) + timedelta(days=15)
    service._usage_fetcher = AsyncMock(return_value={})
    stats = await service.tick()
    addon, _, user = await _reload(db)

    assert addon.status == loc_addon.STATUS_PAUSED
    assert addon.paused_remaining_seconds == remaining
    assert stats['checked'] == 1 and stats['paused'] == 0 and stats['expired'] == 0
    assert bot.send_message.await_count == 1
    assert user.balance_kopeks == 20000
    assert synced == [[]]
    service._usage_fetcher.assert_not_awaited()


async def test_tick_resumes_after_renewal_and_notifies(db):
    now = datetime.now(UTC)
    _, subscription, _ = await _with_addon(
        db,
        status=loc_addon.STATUS_PAUSED,
        paused_at=now - timedelta(days=3),
        paused_remaining_seconds=20 * 86400,
        used=4 * GB,
    )
    await _set_subscription(db, subscription, status='active', end_in=timedelta(days=30))
    service, bot, synced = _service(db, usage_total=1 * GB)

    stats = await service.tick()
    addon, subscription, _ = await _reload(db)

    assert stats['resumed'] == 1
    assert addon.status == loc_addon.STATUS_ACTIVE
    assert addon.resume_notice_pending is False
    assert addon.used_bytes == 4 * GB and addon.used_offset_bytes == 4 * GB
    assert subscription.addon_squads == [SQUAD]
    assert synced == [[SQUAD]]
    assert bot.send_message.await_count == 1
    assert 'снова работает' in bot.send_message.await_args.kwargs['text']
    assert _buttons(bot) == ['locaddon_menu']


async def test_resume_notice_sent_once_for_crud_resume(db):
    await _with_addon(db, resume_notice_pending=True)
    service, bot, synced = _service(db, usage_total=1 * GB)

    stats = await service.tick()
    addon, subscription, _ = await _reload(db)

    assert addon.resume_notice_pending is False
    assert stats['resumed'] == 0
    assert bot.send_message.await_count == 1
    assert 'снова работает' in bot.send_message.await_args.kwargs['text']
    # Паузу сняли вне тика: сквады не менялись, но панель всё равно синкается один раз
    assert subscription.addon_squads == [SQUAD]
    assert synced == [[SQUAD]]

    await service.tick()
    assert bot.send_message.await_count == 1
    assert synced == [[SQUAD]]


async def test_reminder_skipped_when_subscription_ends_first(db):
    _, subscription, _ = await _with_addon(db, balance=100, end_in=timedelta(hours=12))
    await _set_subscription(db, subscription, status='active', end_in=timedelta(hours=6))
    service, bot, _ = _service(db, usage_total=1 * GB)

    await service.tick()
    addon, _, _ = await _reload(db)

    assert addon.reminded_expiry is True
    bot.send_message.assert_not_awaited()


async def test_usage_counts_offset(db):
    await _with_addon(db, used_offset_bytes=5 * GB)
    service, _, _ = _service(db, usage_total=3 * GB)

    await service.tick()
    addon, _, _ = await _reload(db)

    assert addon.used_bytes == 7 * GB


async def test_usage_skipped_when_window_rebased_after_snapshot(db):
    from sqlalchemy import update

    await _with_addon(db, used=5 * GB)
    service, _, _ = _service(db, usage_total=1 * GB + 20 * GB)
    fetch = service._usage_fetcher

    async def fetch_then_resume(start, end):
        # Пока тик читает трафик старого окна, продление (crud) снимает паузу и сдвигает окно на сегодня.
        await db.execute(
            update(LocationAddon).values(period_start=datetime.now(UTC), baseline_bytes=0, used_offset_bytes=5 * GB)
        )
        await db.commit()
        return await fetch(start, end)

    service._usage_fetcher = fetch_then_resume

    stats = await service.tick()
    addon, _, _ = await _reload(db)

    assert stats['checked'] == 1
    assert addon.used_bytes == 5 * GB


async def test_addon_ended_before_subscription_became_inactive_expires_without_charge(db):
    _, subscription, _ = await _with_addon(db, balance=20000, end_in=-timedelta(days=2))
    await _set_subscription(db, subscription, status='expired', end_in=-timedelta(days=1))
    service, _, synced = _service(db, usage_total=5 * GB)

    stats = await service.tick()
    addon, subscription, user = await _reload(db)

    assert stats['expired'] == 1 and stats['paused'] == 0 and stats['renewed'] == 0
    assert addon.status == loc_addon.STATUS_EXPIRED
    assert user.balance_kopeks == 20000
    assert subscription.addon_squads == []
    assert synced == [[]]


async def test_limited_addon_pauses_with_subscription(db):
    _, subscription, _ = await _with_addon(db, status=loc_addon.STATUS_LIMITED, used=51 * GB)
    await _set_subscription(db, subscription, status='expired', end_in=-timedelta(hours=1))
    service, bot, _ = _service(db, usage_total=1 * GB + 51 * GB)

    stats = await service.tick()
    addon, subscription, _ = await _reload(db)

    assert stats['paused'] == 1
    assert addon.status == loc_addon.STATUS_PAUSED
    assert _approx(addon.paused_remaining_seconds, timedelta(days=10, hours=1))
    assert loc_addon.remaining_bytes(addon) == 0
    assert subscription.addon_squads == []
    assert bot.send_message.await_count == 1


def test_days_text_rounds_up():
    from app.localization.texts import get_texts
    from app.services.location_addon.texts import days_text

    texts = get_texts('ru')
    assert days_text(texts, 1) == '1 дн.'
    assert days_text(texts, 0) == '1 дн.'
    assert days_text(texts, 10 * 86400 + 3600) == '11 дн.'


async def test_disabled_feature_does_nothing(db, monkeypatch):
    from app.config import settings

    await _with_addon(db)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_ENABLED', False)
    service, bot, _ = _service(db, usage_total=40 * GB)

    stats = await service.tick()

    assert stats['checked'] == 0


async def test_user_without_telegram_gets_email(db, monkeypatch):
    from app.services import notification_delivery_service as delivery
    from app.services.notification_types import NotificationType

    user, _, _ = await _with_addon(db, warned_usage=True)
    user.telegram_id = None
    user.email = 'u@example.com'
    user.email_verified = True
    await db.commit()
    sent = []

    async def fake_send(**kwargs):
        sent.append(kwargs)
        return True

    monkeypatch.setattr(delivery.notification_delivery_service, 'send_notification', fake_send)
    service, bot, _ = _service(db, usage_total=1 * GB + 50 * GB)

    await service.tick()

    assert bot.send_message.await_count == 0
    assert len(sent) == 1
    assert sent[0]['notification_type'] is NotificationType.LOCATION_ADDON
    assert sent[0]['context']['title'] == 'ГБ премиум-локации закончились'
    assert '<' not in sent[0]['context']['message'] and '{e:' not in sent[0]['context']['message']


async def test_notify_user_prefers_given_bot_and_renders_text(db):
    user, _ = await seed(db)
    service, own_bot, _ = _service(db, usage_total=0)
    given = AsyncMock()

    await service.notify_user(
        user,
        'FORK_LOCADDON_AUTO_TOPUP',
        {'gb': 20, 'price': '50 ₽', 'left': '50 ГБ', 'end_date': '01.01.2027'},
        bot=given,
    )

    assert own_bot.send_message.await_count == 0
    text = given.send_message.await_args.kwargs['text']
    assert 'добавлено 20 ГБ' in text and '50 ₽' in text and '{' not in text


def test_email_parts_strip_markup():
    from app.services.location_addon.usage_service import email_parts

    title, message = email_parts('{e:bell} <b>Премиум-локация:</b> израсходовано 25 ГБ из 50 ГБ.')
    assert title == 'Премиум-локация'
    assert message.endswith('израсходовано 25 ГБ из 50 ГБ.') and '<b>' not in message
