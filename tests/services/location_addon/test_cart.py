"""Покупка опции из корзины после пополнения: нехватка денег → пополнение → опция подключена."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.models import User
from app.services import subscription_auto_purchase_service as auto
from app.services.location_addon import cart as locaddon_cart, service as loc_addon
from app.services.location_addon.usage_service import location_addon_usage_service
from app.services.user_cart_service import user_cart_service

from .conftest import GB, SUB_ID, USER_ID, seed


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def no_panel(monkeypatch):
    async def fake_sync(db, subscription):
        return True

    async def fake_baseline(panel_id, moment):
        return 0

    monkeypatch.setattr(loc_addon, 'sync_panel', fake_sync)
    monkeypatch.setattr(loc_addon, 'baseline_for', fake_baseline)


@pytest.fixture(autouse=True)
def carts(monkeypatch):
    """Redis корзин в памяти: глобальный ключ и ключи по подпискам."""
    store: dict = {'global': {}, 'sub': {}}

    async def save_user_cart(user_id, data, ttl=None):
        store['global'][user_id] = dict(data)
        if data.get('subscription_id') is not None:
            store['sub'][(user_id, int(data['subscription_id']))] = dict(data)
        return True

    async def get_user_cart(user_id):
        return store['global'].get(user_id)

    async def get_subscription_cart(user_id, subscription_id):
        return store['sub'].get((user_id, subscription_id))

    async def delete_subscription_cart(user_id, subscription_id):
        return store['sub'].pop((user_id, subscription_id), None) is not None

    async def delete_global_cart_only(user_id):
        return store['global'].pop(user_id, None) is not None

    async def delete_user_cart(user_id):
        store['global'].pop(user_id, None)
        return True

    async def delete_processed_cart(user_id, cart_data):
        # Как Lua-скрипт сервиса: удаляем только ту же ревизию корзины (здесь — тот же payload).
        removed = 0
        if store['global'].get(user_id) == cart_data:
            del store['global'][user_id]
            removed += 1
        key = (user_id, int(cart_data.get('subscription_id') or 0))
        if store['sub'].get(key) == cart_data:
            del store['sub'][key]
            removed += 1
        return bool(removed)

    for name, fn in (
        ('save_user_cart', save_user_cart),
        ('get_user_cart', get_user_cart),
        ('get_subscription_cart', get_subscription_cart),
        ('delete_subscription_cart', delete_subscription_cart),
        ('delete_global_cart_only', delete_global_cart_only),
        ('delete_user_cart', delete_user_cart),
        ('delete_processed_cart', delete_processed_cart),
    ):
        monkeypatch.setattr(user_cart_service, name, fn)
    return store


@pytest.fixture(autouse=True)
def notices(monkeypatch):
    sent = []

    async def notify_user(user, key, values, *, bot=None):
        sent.append((user.id, key, values))

    monkeypatch.setattr(location_addon_usage_service, 'notify_user', notify_user)
    return sent


async def test_save_cart_marks_intent_with_price_of_mode(carts):
    await locaddon_cart.save_cart(USER_ID, SUB_ID, locaddon_cart.CART_MODE_BUY, source='bot')
    cart = carts['sub'][(USER_ID, SUB_ID)]
    assert cart['cart_mode'] == 'location_addon' and cart['return_to_cart'] is True
    assert cart['price_kopeks'] == 10000 and cart['subscription_id'] == SUB_ID

    await locaddon_cart.save_cart(USER_ID, SUB_ID, locaddon_cart.CART_MODE_TOPUP, source='cabinet')
    assert carts['global'][USER_ID]['price_kopeks'] == 5000


async def test_topup_completes_purchase_and_forgets_cart(db, carts, notices):
    user, _ = await seed(db, balance=10000)
    await locaddon_cart.save_cart(USER_ID, SUB_ID, locaddon_cart.CART_MODE_BUY, source='bot')

    assert await locaddon_cart.complete_from_cart(db, user, carts['global'][USER_ID]) is True

    addon = await loc_addon.get_addon(db, SUB_ID)
    assert addon.status == loc_addon.STATUS_ACTIVE
    assert (await db.get(User, USER_ID)).balance_kopeks == 0
    assert carts == {'global': {}, 'sub': {}}
    assert [key for _, key, _ in notices] == ['FORK_LOCADDON_AUTO_BOUGHT']
    assert notices[0][2]['gb'] == 50


async def test_still_short_after_topup_keeps_cart(db, carts, notices):
    user, _ = await seed(db, balance=5000)
    await locaddon_cart.save_cart(USER_ID, SUB_ID, locaddon_cart.CART_MODE_BUY, source='bot')

    assert await locaddon_cart.complete_from_cart(db, user, carts['global'][USER_ID]) is False

    assert await loc_addon.get_addon(db, SUB_ID) is None
    assert USER_ID in carts['global'] and notices == []


async def test_topup_cart_adds_gb_to_running_addon(db, carts, notices):
    user, subscription = await seed(db, balance=10000 + 5000)
    assert (await loc_addon.purchase(db, user, subscription)).result == loc_addon.BuyResult.OK
    await locaddon_cart.save_cart(USER_ID, SUB_ID, locaddon_cart.CART_MODE_TOPUP, source='bot')

    assert await locaddon_cart.complete_from_cart(db, user, carts['global'][USER_ID]) is True

    addon = await loc_addon.get_addon(db, SUB_ID)
    assert addon.extra_gb == 20 and loc_addon.limit_bytes(addon) == 70 * GB
    assert [key for _, key, _ in notices] == ['FORK_LOCADDON_AUTO_TOPUP']
    assert notices[0][2]['left'] == '70 ГБ'


async def test_cart_dropped_without_charge_when_addon_already_running(db, carts, notices):
    user, subscription = await seed(db, balance=10000 * 2)
    await loc_addon.purchase(db, user, subscription)
    await locaddon_cart.save_cart(USER_ID, SUB_ID, locaddon_cart.CART_MODE_BUY, source='bot')

    assert await locaddon_cart.complete_from_cart(db, user, carts['global'][USER_ID]) is False

    assert (await db.get(User, USER_ID)).balance_kopeks == 10000
    assert carts == {'global': {}, 'sub': {}} and notices == []


async def test_direct_purchase_clears_only_addon_cart(carts):
    await locaddon_cart.save_cart(USER_ID, SUB_ID, locaddon_cart.CART_MODE_TOPUP, source='bot')
    await locaddon_cart.clear_cart(USER_ID, SUB_ID)
    assert carts == {'global': {}, 'sub': {}}

    traffic = {'cart_mode': 'add_traffic', 'subscription_id': SUB_ID, 'price_kopeks': 100}
    await user_cart_service.save_user_cart(USER_ID, traffic)
    await locaddon_cart.clear_cart(USER_ID, SUB_ID)
    assert carts['global'][USER_ID]['cart_mode'] == 'add_traffic'


async def test_auto_purchase_dispatches_addon_modes(db, monkeypatch):
    user, _ = await seed(db)
    complete = AsyncMock(return_value=True)
    monkeypatch.setattr(locaddon_cart, 'complete_from_cart', complete)

    for mode in sorted(locaddon_cart.CART_MODES):
        cart = {'cart_mode': mode, 'subscription_id': SUB_ID, 'price_kopeks': 10000}
        assert await auto._process_single_cart(db, user, cart) is True
    assert complete.await_count == 2


def test_cart_modes_known_to_auto_purchase():
    assert auto.LOCATION_ADDON_CART_MODES == locaddon_cart.CART_MODES
    # Кнопка «Вернуться к оформлению» ведёт такие корзины тем же путём, что докупку трафика
    assert locaddon_cart.CART_MODES <= auto.ADDON_CART_MODES


async def test_bot_insufficient_funds_saves_cart(monkeypatch, carts):
    from app.handlers.subscription import location_addon as handler

    async def purchase(db, user, subscription):
        return loc_addon.BuyOutcome(loc_addon.BuyResult.INSUFFICIENT_FUNDS, None, 10000)

    monkeypatch.setattr(loc_addon, 'purchase', purchase)
    callback = MagicMock()
    callback.message.edit_text = AsyncMock()
    callback.answer = AsyncMock()
    db_user = SimpleNamespace(id=USER_ID, language='ru', subscription=SimpleNamespace(id=SUB_ID))

    await handler.execute_purchase(callback, db_user, None)

    assert carts['sub'][(USER_ID, SUB_ID)]['cart_mode'] == locaddon_cart.CART_MODE_BUY
