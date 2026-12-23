"""Маршруты опции в кабинете: ответы и коды ошибок поверх сервиса."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.cabinet.routes.subscription_modules import location_addon as route
from app.services.location_addon import service as loc_addon


GB = 1024**3
USER = SimpleNamespace(id=7, username=None, email='a@b.c', full_name='', restriction_subscription=False)


def _sub(days: int = 20, **kw):
    values = {
        'id': 70,
        'is_trial': False,
        'status': 'active',
        'end_date': datetime.now(UTC) + timedelta(days=days),
    }
    values.update(kw)
    return SimpleNamespace(**values)


def _addon(**kw):
    values = {
        'status': 'active',
        'used_bytes': 3 * GB,
        'traffic_limit_gb': 50,
        'extra_gb': 0,
        'end_date': datetime.now(UTC) + timedelta(days=30),
        'autopay': True,
    }
    values.update(kw)
    return SimpleNamespace(**values)


@pytest.fixture
def client(monkeypatch):
    state = {'sub': _sub(), 'addon': None, 'notified': [], 'carts': []}

    async def resolve(db, user, subscription_id):
        return state['sub']

    async def get_addon(db, subscription_id, lock=False):
        return state['addon']

    async def notify(user, text):
        state['notified'].append(text)

    monkeypatch.setattr(route, 'resolve_subscription', resolve)
    monkeypatch.setattr(loc_addon, 'get_addon', get_addon)

    async def save_cart(user_id, subscription_id, mode, *, source):
        state['carts'].append(('save', user_id, subscription_id, mode, source))

    async def clear_cart(user_id, subscription_id):
        state['carts'].append(('clear', user_id, subscription_id))

    monkeypatch.setattr(route, '_notify_admins', notify)
    monkeypatch.setattr(route.locaddon_cart, 'save_cart', save_cart)
    monkeypatch.setattr(route.locaddon_cart, 'clear_cart', clear_cart)
    app = FastAPI()
    app.include_router(route.router, prefix='/subscription')
    app.dependency_overrides[get_current_cabinet_user] = lambda: USER
    app.dependency_overrides[get_cabinet_db] = lambda: None
    return TestClient(app), state


def test_status_without_addon_offers_purchase(client):
    http, _ = client
    body = http.get('/subscription/location-addon').json()
    assert body['available'] is True and body['eligible'] is True
    assert body['price_kopeks'] == 10000 and body['traffic_gb'] == 50 and body['addon'] is None


def test_status_of_running_addon(client):
    http, state = client
    state['addon'] = _addon(extra_gb=20)
    addon = http.get('/subscription/location-addon').json()['addon']
    assert addon['running'] is True and addon['limit_bytes'] == 70 * GB and addon['used_bytes'] == 3 * GB


def test_state_reports_pause(client):
    http, state = client
    state['sub'] = _sub(status='expired', end_date=datetime.now(UTC) - timedelta(days=1))
    state['addon'] = _addon(status='paused', paused_remaining_seconds=20 * 86400, used_bytes=5 * GB)
    addon = http.get('/subscription/location-addon').json()['addon']
    assert addon['status'] == 'paused' and addon['paused'] is True and addon['running'] is False
    assert addon['paused_remaining_seconds'] == 20 * 86400 and addon['used_bytes'] == 5 * GB


def test_running_addon_is_not_paused(client):
    http, state = client
    state['addon'] = _addon()
    addon = http.get('/subscription/location-addon').json()['addon']
    assert addon['paused'] is False and addon['paused_remaining_seconds'] is None


def test_topup_allowed_on_pause(client, monkeypatch):
    http, state = client
    state['sub'] = _sub(status='expired', end_date=datetime.now(UTC) - timedelta(days=1))
    paused = _addon(status='paused', paused_remaining_seconds=20 * 86400)
    state['addon'] = paused

    async def buy_topup(db, user, sub):
        paused.extra_gb += 20
        return loc_addon.BuyOutcome(loc_addon.BuyResult.OK, paused)

    monkeypatch.setattr(loc_addon, 'buy_topup', buy_topup)
    response = http.post('/subscription/location-addon/topup')
    assert response.status_code == 200
    body = response.json()['addon']
    assert body['paused'] is True and body['limit_bytes'] == 70 * GB


def test_trial_is_not_eligible(client):
    http, state = client
    state['sub'] = _sub(is_trial=True)
    assert http.get('/subscription/location-addon').json()['eligible'] is False


def test_purchase_insufficient_funds_is_402_with_missing_amount(client, monkeypatch):
    http, state = client

    async def purchase(db, user, sub):
        return loc_addon.BuyOutcome(loc_addon.BuyResult.INSUFFICIENT_FUNDS, None, 4000)

    monkeypatch.setattr(loc_addon, 'purchase', purchase)
    response = http.post('/subscription/location-addon/purchase')
    assert response.status_code == 402
    assert response.json()['detail']['code'] == 'insufficient_funds'
    assert response.json()['detail']['missing_amount'] == 4000
    assert response.json()['detail']['cart_saved'] is True
    assert state['notified'] == []
    # Пополнение доведёт покупку до конца
    assert state['carts'] == [('save', 7, 70, 'location_addon', 'cabinet')]


def test_purchase_ok_returns_state_and_notifies_admins(client, monkeypatch):
    http, state = client

    async def purchase(db, user, sub):
        return loc_addon.BuyOutcome(loc_addon.BuyResult.OK, _addon(used_bytes=0))

    monkeypatch.setattr(loc_addon, 'purchase', purchase)
    response = http.post('/subscription/location-addon/purchase')
    assert response.status_code == 200
    assert response.json()['addon']['running'] is True
    assert len(state['notified']) == 1 and 'кабинет' in state['notified'][0]
    assert state['carts'] == [('clear', 7, 70)]


def test_purchase_not_eligible_is_400(client, monkeypatch):
    http, _ = client

    async def purchase(db, user, sub):
        return loc_addon.BuyOutcome(loc_addon.BuyResult.NOT_ACTIVE)

    monkeypatch.setattr(loc_addon, 'purchase', purchase)
    response = http.post('/subscription/location-addon/purchase')
    assert response.status_code == 400 and response.json()['detail']['code'] == 'not_eligible'


def test_purchase_restricted_user_is_403(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr(USER, 'restriction_subscription', True)
    assert http.post('/subscription/location-addon/purchase').status_code == 403


def test_autopay_without_running_addon_is_400(client, monkeypatch):
    http, _ = client

    async def set_autopay(db, subscription_id, enabled):
        return None

    monkeypatch.setattr(loc_addon, 'set_autopay', set_autopay)
    response = http.patch('/subscription/location-addon/autopay', json={'enabled': False})
    assert response.status_code == 400


def test_autopay_toggle(client, monkeypatch):
    http, _ = client

    async def set_autopay(db, subscription_id, enabled):
        return _addon(autopay=enabled)

    monkeypatch.setattr(loc_addon, 'set_autopay', set_autopay)
    response = http.patch('/subscription/location-addon/autopay', json={'enabled': False})
    assert response.status_code == 200 and response.json()['addon']['autopay'] is False


async def _autopay_with_real_service(db, monkeypatch, *, addon_status: str, **addon_fields):
    from fastapi import HTTPException

    from app.database.models import LocationAddon

    from .conftest import SUB_ID, USER_ID, seed

    user, subscription = await seed(db, sub_status='expired', days=-3)
    now = datetime.now(UTC)
    db.add(
        LocationAddon(
            user_id=USER_ID,
            subscription_id=SUB_ID,
            status=addon_status,
            period_start=now - timedelta(days=10),
            end_date=now - timedelta(days=1),
            traffic_limit_gb=50,
            autopay=True,
            **addon_fields,
        )
    )
    await db.commit()

    async def resolve(db_, user_, subscription_id):
        return subscription

    monkeypatch.setattr(route, 'resolve_subscription', resolve)
    request = route.LocationAddonAutopayRequest(enabled=False)
    try:
        response = await route.set_location_addon_autopay(request, user=user, db=db, subscription_id=None)
    except HTTPException as error:
        response = error
    db.expire_all()
    return response, await loc_addon.get_addon(db, SUB_ID)


async def test_autopay_toggle_on_paused_addon_is_allowed(db, monkeypatch):
    response, addon = await _autopay_with_real_service(
        db, monkeypatch, addon_status=loc_addon.STATUS_PAUSED, paused_remaining_seconds=20 * 86400
    )
    assert response.addon.paused is True and response.addon.autopay is False
    assert addon.autopay is False


async def test_autopay_toggle_on_expired_addon_is_400_and_not_saved(db, monkeypatch):
    from fastapi import HTTPException

    response, addon = await _autopay_with_real_service(db, monkeypatch, addon_status=loc_addon.STATUS_EXPIRED)
    assert isinstance(response, HTTPException) and response.status_code == 400
    assert addon.autopay is True
