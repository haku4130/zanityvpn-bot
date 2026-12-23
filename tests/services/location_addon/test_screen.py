"""Экран опции и кнопка на экране подписки."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.database.models import LocationAddon
from app.handlers.subscription.location_addon import build_screen
from app.keyboards.inline import _fork_location_addon_row
from app.localization.texts import get_texts
from app.services.location_addon import service as loc_addon
from app.services.location_addon.texts import DEFAULTS, locaddon_text

from .conftest import GB


def _sub(**kw):
    base = dict(id=1, status='active', is_trial=False, end_date=datetime.now(UTC) + timedelta(days=10))
    base.update(kw)
    return SimpleNamespace(**base)


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_intro_offers_purchase_to_paid_subscription():
    text, markup = build_screen(get_texts('ru'), _sub(), None)
    assert 'Премиум-локация' in text and '50 ГБ' in text
    assert len(text) < 300
    assert _callbacks(markup) == ['locaddon_buy', 'locaddon_details', 'menu_subscription']


def test_intro_without_eligible_subscription_has_no_buy_button():
    _, markup = build_screen(get_texts('ru'), _sub(is_trial=True), None)
    assert _callbacks(markup) == ['locaddon_details', 'menu_subscription']


def test_details_screen_lists_limits_and_offers_purchase():
    from app.handlers.subscription.location_addon import build_details

    text, markup = build_details(get_texts('ru'), _sub())
    assert 'своим лимитом трафика' in text and 'встанет на паузу' in text
    assert _callbacks(markup) == ['locaddon_buy', 'locaddon_menu']


def test_running_addon_shows_usage_topup_and_autopay():
    now = datetime.now(UTC)
    addon = LocationAddon(
        status=loc_addon.STATUS_LIMITED,
        end_date=now + timedelta(days=3),
        traffic_limit_gb=50,
        extra_gb=0,
        used_bytes=50 * GB,
        autopay=True,
    )
    text, markup = build_screen(get_texts('ru'), _sub(), addon)
    assert '50 ГБ' in text and 'отключена' in text
    assert 'после обновления подписки' not in text
    assert _callbacks(markup) == ['locaddon_topup_ask', 'locaddon_autopay_off', 'menu_subscription']


def test_subscription_keyboard_row_only_when_configured_and_paid(monkeypatch):
    from app.config import settings

    texts = get_texts('ru')
    assert _fork_location_addon_row(texts, _sub())[0].callback_data == 'locaddon_menu'
    assert _fork_location_addon_row(texts, _sub(is_trial=True)) is None
    monkeypatch.setattr(settings, 'LOCATION_ADDON_ENABLED', False)
    assert _fork_location_addon_row(texts, _sub()) is None


def test_texts_without_theme_have_plain_emoji(monkeypatch):
    from app.services.location_addon import texts as module

    monkeypatch.setattr(module, 'has_fork_text', lambda texts, key: False)
    value = locaddon_text(get_texts('ru'), 'FORK_LOCADDON_BUY_BUTTON', price='100 ₽')
    assert value == '🛒 Подключить за 100 ₽'
    assert all('{e:' not in module._plain(v) for v in DEFAULTS.values())


async def _confirm_text(days_left: int) -> str:
    from unittest.mock import AsyncMock, MagicMock

    from app.handlers.subscription.location_addon import show_confirm

    callback = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    db_user = SimpleNamespace(language='ru', subscription=_sub(end_date=datetime.now(UTC) + timedelta(days=days_left)))
    await show_confirm(callback, db_user, None)
    return callback.message.edit_text.await_args.args[0]


async def test_confirm_warns_when_subscription_ends_before_addon():
    assert 'Когда подписка закончится' in await _confirm_text(5)


async def test_confirm_has_no_warning_for_long_subscription():
    assert 'Когда подписка закончится' not in await _confirm_text(60)


def _running(status=loc_addon.STATUS_ACTIVE, used=3 * GB):
    return LocationAddon(
        status=status,
        end_date=datetime.now(UTC) + timedelta(days=12),
        traffic_limit_gb=50,
        extra_gb=0,
        used_bytes=used,
        autopay=True,
    )


def test_subscription_line_shows_usage_and_date():
    from app.handlers.subscription.location_addon import subscription_line

    line = subscription_line(get_texts('ru'), _running())
    assert 'Премиум-локация' in line and '3' in line and '50' in line and 'до' in line


def test_subscription_line_when_limited_and_absent_when_not_running():
    from app.handlers.subscription.location_addon import subscription_line

    assert 'ГБ закончились' in subscription_line(get_texts('ru'), _running(status=loc_addon.STATUS_LIMITED))
    assert subscription_line(get_texts('ru'), _running(status=loc_addon.STATUS_EXPIRED)) is None
    assert subscription_line(get_texts('ru'), None) is None


async def test_topup_asks_for_confirmation_before_charging(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from app.handlers.subscription import location_addon as handler

    async def get_addon(db, subscription_id, lock=False):
        return _running(status=loc_addon.STATUS_LIMITED)

    buy = AsyncMock()
    monkeypatch.setattr(loc_addon, 'get_addon', get_addon)
    monkeypatch.setattr(loc_addon, 'buy_topup', buy)
    callback = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    db_user = SimpleNamespace(language='ru', subscription=_sub())

    await handler.show_topup_confirm(callback, db_user, None)

    text = callback.message.edit_text.await_args.args[0]
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert 'Докупить 20 ГБ?' in text and '50' in text
    assert _callbacks(markup) == ['locaddon_topup', 'locaddon_menu']
    buy.assert_not_awaited()


def _paused(used=5 * GB, autopay=True):
    return LocationAddon(
        status=loc_addon.STATUS_PAUSED,
        end_date=datetime.now(UTC) - timedelta(days=1),
        paused_remaining_seconds=20 * 86400,
        traffic_limit_gb=50,
        extra_gb=0,
        used_bytes=used,
        autopay=autopay,
    )


def test_paused_addon_screen():
    text, markup = build_screen(get_texts('ru'), _sub(status='expired'), _paused())
    assert 'на паузе' in text and '20 дн.' in text and '45 ГБ' in text
    assert _callbacks(markup) == [
        'subscription_extend',
        'locaddon_topup_ask',
        'locaddon_autopay_off',
        'menu_subscription',
    ]


def test_subscription_line_paused():
    from app.handlers.subscription.location_addon import subscription_line

    line = subscription_line(get_texts('ru'), _paused())
    assert 'на паузе' in line and '20 дн.' in line


def test_confirm_warning_mentions_pause():
    text = locaddon_text(get_texts('ru'), 'FORK_LOCADDON_SUB_ENDS_FIRST', date='01.01.2027', period='30 дн.')
    assert 'встанет на паузу' in text


async def test_topup_confirm_for_paused_addon(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from app.handlers.subscription import location_addon as handler

    async def get_addon(db, subscription_id, lock=False):
        return _paused()

    monkeypatch.setattr(loc_addon, 'get_addon', get_addon)
    callback = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    db_user = SimpleNamespace(language='ru', subscription=_sub(status='expired'))

    await handler.show_topup_confirm(callback, db_user, None)

    text = callback.message.edit_text.await_args.args[0]
    markup = callback.message.edit_text.await_args.kwargs['reply_markup']
    assert 'Опция на паузе' in text
    assert _callbacks(markup) == ['locaddon_topup', 'locaddon_menu']


async def test_admin_block_paused(db):
    from app.handlers.admin.users import _location_addon_block

    from .conftest import SUB_ID, USER_ID, seed

    _, subscription = await seed(db)
    addon = _paused()
    addon.subscription_id = SUB_ID
    addon.user_id = USER_ID
    addon.period_start = datetime.now(UTC) - timedelta(days=11)
    db.add(addon)
    await db.commit()

    line, button = await _location_addon_block(db, subscription, USER_ID, '')
    assert 'на паузе' in line and '20 дн.' in line
    assert button.callback_data == f'admin_locaddon_revoke_{USER_ID}'
