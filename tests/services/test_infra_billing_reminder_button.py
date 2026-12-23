"""Кнопка «✅ Оплатил» под напоминанием панели об оплате ноды."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.external.remnawave_api import InfraBillingNode
from app.services import remnawave_webhook_service
from app.services.remnawave_webhook_service import RemnaWaveWebhookService


CRM_EVENT = 'crm.infra_billing_node_payment_in_48hrs'
NEXT_AT = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)
UUID_1 = '11111111-1111-1111-1111-111111111111'
UUID_2 = '22222222-2222-2222-2222-222222222222'


def _node(uuid=UUID_1, label='NODE-1', provider='HostA', at=NEXT_AT) -> InfraBillingNode:
    return InfraBillingNode(
        uuid=uuid, node_uuid=None, provider_uuid='p', provider_name=provider, label=label, next_billing_at=at
    )


def _data(node_name='NODE-1', provider='HostA') -> dict:
    return {
        'nodeName': node_name,
        'providerName': provider,
        'nextBillingAt': '2026-11-24T01:00:00.000Z',
        'loginUrl': 'https://hoster.example/',
    }


def _service(monkeypatch, nodes=None, *, enabled=True, error=None, delay=None):
    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_ENABLED', enabled)
    svc = RemnaWaveWebhookService(MagicMock())
    svc._admin_service = MagicMock()
    svc._admin_service.send_webhook_notification = AsyncMock(return_value=True)
    api = MagicMock()

    async def _get():
        if delay is not None:
            await asyncio.sleep(delay)
        if error is not None:
            raise error
        return nodes or []

    api.get_infra_billing_nodes = AsyncMock(side_effect=_get)

    @asynccontextmanager
    async def _client():
        yield api

    fake = MagicMock()
    fake.is_configured = True
    fake.get_api_client = _client
    monkeypatch.setattr(remnawave_webhook_service, 'remnawave_service', fake)
    return svc, api


def _markup(svc):
    return svc._admin_service.send_webhook_notification.await_args.kwargs.get('reply_markup')


async def test_crm_reminder_gets_paid_button(monkeypatch):
    svc, _ = _service(monkeypatch, [_node()])
    assert await svc._process_admin_event(CRM_EVENT, _data()) is True
    markup = _markup(svc)
    button = markup.inline_keyboard[0][0]
    assert button.text == '✅ Оплатил'
    assert button.callback_data == f'ibill:paid:{UUID_1}:1795482000'


async def test_named_billing_record_matches_by_name(monkeypatch):
    node = _node(uuid=UUID_2, label='NODE-2 (tools)', provider='HostB')
    svc, _ = _service(monkeypatch, [_node(), node])
    await svc._process_admin_event(CRM_EVENT, _data('NODE-2 (tools)', 'HostB'))
    assert _markup(svc).inline_keyboard[0][0].callback_data.startswith(f'ibill:paid:{node.uuid}:')


async def test_ambiguous_narrowed_by_date(monkeypatch):
    other = _node(uuid=UUID_2, at=datetime(2026, 12, 24, 1, 0, tzinfo=UTC))
    svc, _ = _service(monkeypatch, [other, _node()])
    await svc._process_admin_event(CRM_EVENT, _data())
    assert UUID_1 in _markup(svc).inline_keyboard[0][0].callback_data


@pytest.mark.parametrize('nodes', [[], [_node(uuid=UUID_1), _node(uuid=UUID_2)], [_node(label='OTHER')]])
async def test_ambiguous_or_missing_node_sends_without_button(monkeypatch, nodes):
    svc, _ = _service(monkeypatch, nodes)
    assert await svc._process_admin_event(CRM_EVENT, _data()) is True
    assert _markup(svc) is None


async def test_api_error_sends_without_button(monkeypatch):
    svc, _ = _service(monkeypatch, error=RuntimeError('boom'))
    assert await svc._process_admin_event(CRM_EVENT, _data()) is True
    assert _markup(svc) is None


async def test_api_timeout_sends_without_button(monkeypatch):
    monkeypatch.setattr(remnawave_webhook_service, '_BILLING_LOOKUP_TIMEOUT', 0.05)
    svc, _ = _service(monkeypatch, [_node()], delay=5)
    assert await svc._process_admin_event(CRM_EVENT, _data()) is True
    assert _markup(svc) is None


async def test_flag_off_no_button(monkeypatch):
    svc, api = _service(monkeypatch, [_node()], enabled=False)
    assert await svc._process_admin_event(CRM_EVENT, _data()) is True
    assert _markup(svc) is None
    api.get_infra_billing_nodes.assert_not_called()


async def test_node_event_has_no_button(monkeypatch):
    svc, api = _service(monkeypatch, [_node()])
    await svc._process_admin_event('node.modified', {'node': {'name': 'x'}})
    assert _markup(svc) is None
    api.get_infra_billing_nodes.assert_not_called()
