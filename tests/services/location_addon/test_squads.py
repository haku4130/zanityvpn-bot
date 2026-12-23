"""Сквад опции уходит в панель вместе с тарифными и не попадает обратно в connected_squads."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.services.location_addon.squads import with_addon_squads, without_addon_squads
from app.services.panel_sync import PanelSnapshot, project_onto_subscription
from app.services.panel_sync.payload import build_panel_payload

from .conftest import SQUAD


NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def test_with_addon_squads_keeps_order_and_dedups():
    sub = SimpleNamespace(addon_squads=[SQUAD])
    assert with_addon_squads(['a', 'b'], sub) == ['a', 'b', SQUAD]
    assert with_addon_squads(['a', SQUAD], sub) == ['a', SQUAD]
    assert with_addon_squads(['a'], SimpleNamespace()) == ['a']
    assert with_addon_squads(None, SimpleNamespace(addon_squads=None)) == []


def test_without_addon_squads_drops_configured_squad_even_if_not_recorded():
    assert without_addon_squads(['a', SQUAD], SimpleNamespace(addon_squads=[])) == ['a']
    assert without_addon_squads(['a', 'x'], SimpleNamespace(addon_squads=['x'])) == ['a']


def _user():
    return SimpleNamespace(
        id=1, full_name='U', username='u', telegram_id=11, email=None, status='active', remnawave_id=3
    )


def _subscription(**extra):
    now = datetime.now(UTC)
    base = dict(
        id=5,
        status='active',
        is_trial=False,
        end_date=now + timedelta(days=10),
        traffic_limit_gb=0,
        connected_squads=['default'],
        addon_squads=[SQUAD],
        tariff=None,
        device_limit=3,
        remnawave_short_id=None,
    )
    base.update(extra)
    return SimpleNamespace(**base)


def test_payload_sends_tariff_and_addon_squads():
    payload = build_panel_payload(_user(), _subscription(), multi_tariff=False)
    assert payload.active_internal_squads == ('default', SQUAD)


def test_projection_ignores_addon_squad_from_panel():
    sub = _projection_sub(connected_squads=['default'], addon_squads=[SQUAD])

    changed = project_onto_subscription(sub, PanelSnapshot(status='ACTIVE', squads=('default', SQUAD)), now=NOW)

    assert 'connected_squads' not in changed
    assert sub.connected_squads == ['default']


def test_projection_still_takes_tariff_squad_change_from_panel():
    sub = _projection_sub(connected_squads=['default'], addon_squads=[SQUAD])

    project_onto_subscription(sub, PanelSnapshot(status='ACTIVE', squads=('other', SQUAD)), now=NOW)

    assert sub.connected_squads == ['other']


def test_projection_with_only_addon_squad_keeps_tariff_squads():
    sub = _projection_sub(connected_squads=['default'], addon_squads=[SQUAD])

    project_onto_subscription(sub, PanelSnapshot(status='ACTIVE', squads=(SQUAD,)), now=NOW)

    assert sub.connected_squads == ['default']


def _projection_sub(**kw):
    base = dict(
        id=1,
        status='active',
        end_date=NOW + timedelta(days=30),
        traffic_used_gb=1.0,
        traffic_limit_gb=0,
        device_limit=3,
        remnawave_short_uuid='abc',
        subscription_url='https://old',
        subscription_crypto_link='old-crypto',
        grace_candidate_reason=None,
        grace_candidate_at=None,
        grace_tail_expire_at=None,
        updated_at=None,
        last_webhook_update_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)
