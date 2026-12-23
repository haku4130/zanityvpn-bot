"""Методы Инфра-биллинга панели: чтение нод, сдвиг даты, история оплат."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.external.remnawave_api import RemnaWaveAPI


def _make_api(monkeypatch: pytest.MonkeyPatch, payload: Any) -> tuple[RemnaWaveAPI, list[tuple]]:
    api = RemnaWaveAPI(base_url='https://panel.example', api_key='k')
    calls: list[tuple] = []

    async def fake_make_request(
        method: str, endpoint: str, data: dict | None = None, params: dict | None = None, **kwargs: Any
    ) -> Any:
        calls.append((method, endpoint, data, params, *kwargs.items()))
        return payload

    monkeypatch.setattr(api, '_make_request', fake_make_request)
    return api, calls


async def test_get_infra_billing_nodes_parses_node_and_named_records(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        'response': {
            'totalBillingNodes': 2,
            'billingNodes': [
                {
                    'uuid': 'b-1',
                    'nodeUuid': 'n-1',
                    'providerUuid': 'p-1',
                    'name': None,
                    'nextBillingAt': '2026-11-24T01:00:00.000Z',
                    'provider': {'uuid': 'p-1', 'name': 'HostA'},
                    'node': {'name': 'NODE-1'},
                },
                {
                    'uuid': 'b-2',
                    'nodeUuid': None,
                    'providerUuid': 'p-2',
                    'name': 'NODE-2 (tools)',
                    'nextBillingAt': '2026-11-25T01:00:00.000Z',
                    'provider': {'uuid': 'p-2', 'name': 'HostB'},
                    'node': None,
                },
            ],
        }
    }
    api, calls = _make_api(monkeypatch, payload)
    nodes = await api.get_infra_billing_nodes()
    assert calls == [('GET', '/api/infra-billing/nodes', None, None)]
    assert [n.label for n in nodes] == ['NODE-1', 'NODE-2 (tools)']
    assert nodes[0].next_billing_at == datetime(2026, 11, 24, 1, 0, tzinfo=UTC)
    assert nodes[0].provider_name == 'HostA'
    assert nodes[0].node_uuid == 'n-1'
    assert nodes[1].node_uuid is None
    assert nodes[1].provider_uuid == 'p-2'


async def test_get_infra_billing_nodes_label_falls_back_to_uuid_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        'response': {
            'billingNodes': [
                {
                    'uuid': '12345678-aaaa-bbbb-cccc-dddddddddddd',
                    'providerUuid': 'p',
                    'nextBillingAt': '2026-11-24T01:00:00.000Z',
                    'provider': {'name': 'X'},
                    'node': None,
                }
            ]
        }
    }
    api, _ = _make_api(monkeypatch, payload)
    (node,) = await api.get_infra_billing_nodes()
    assert node.label == '12345678'


async def test_update_infra_billing_nodes_date_sends_patch(monkeypatch: pytest.MonkeyPatch) -> None:
    api, calls = _make_api(monkeypatch, {'response': {}})
    await api.update_infra_billing_nodes_date(['u1'], datetime(2026, 12, 24, 1, 0, tzinfo=UTC))
    assert calls == [
        (
            'PATCH',
            '/api/infra-billing/nodes',
            {'uuids': ['u1'], 'nextBillingAt': '2026-12-24T01:00:00.000Z'},
            None,
        )
    ]


async def test_get_infra_billing_history_passes_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    api, calls = _make_api(monkeypatch, {'response': {'records': [{'uuid': 'h1'}], 'total': 1}})
    records = await api.get_infra_billing_history(size=20)
    assert calls == [('GET', '/api/infra-billing/history', None, {'start': 0, 'size': 20})]
    assert records == [{'uuid': 'h1'}]


async def test_create_infra_billing_history_posts_and_returns_records(monkeypatch: pytest.MonkeyPatch) -> None:
    api, calls = _make_api(monkeypatch, {'response': {'records': [{'uuid': 'h1', 'amount': 850}], 'total': 1}})
    records = await api.create_infra_billing_history('p', 850.0, datetime(2026, 11, 22, 9, 0, tzinfo=UTC))
    assert calls == [
        (
            'POST',
            '/api/infra-billing/history',
            {'providerUuid': 'p', 'amount': 850.0, 'billedAt': '2026-11-22T09:00:00.000Z'},
            None,
            ('retry_transient', False),
        )
    ]
    assert records == [{'uuid': 'h1', 'amount': 850}]


async def test_delete_infra_billing_history_path(monkeypatch: pytest.MonkeyPatch) -> None:
    api, calls = _make_api(monkeypatch, {'response': {}})
    await api.delete_infra_billing_history('h1')
    assert calls == [('DELETE', '/api/infra-billing/history/h1', None, None)]


@pytest.fixture
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    import app.external.remnawave_api as api_module

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(api_module.asyncio, 'sleep', fake_sleep)
    monkeypatch.setattr(api_module.RemnaWaveAPI, '_throttled_until', 0.0)
    return sleeps


async def test_history_post_is_not_retried_on_transient_status(_no_real_sleep: list[float]) -> None:
    """Панель могла записать строку и ответить 503 — повтор POST дал бы дубль в истории."""
    from app.external.remnawave_api import RemnaWaveAPIError
    from tests.external.test_remnawave_3_0_0 import _api_with_session, _FakeResponse

    api, session = _api_with_session(_FakeResponse(503, '{"message":"busy"}'), _FakeResponse(200, '{"response":{}}'))

    with pytest.raises(RemnaWaveAPIError) as raised:
        await api.create_infra_billing_history('p', 850.0, datetime(2026, 11, 22, 9, 0, tzinfo=UTC))

    assert raised.value.status_code == 503
    assert len(session.calls) == 1


async def test_history_post_is_not_retried_on_connection_error(_no_real_sleep: list[float]) -> None:
    import aiohttp

    from app.external.remnawave_api import RemnaWaveTransientError
    from tests.external.test_remnawave_3_0_0 import _api_with_session

    api, session = _api_with_session()
    calls: list[str] = []

    def broken_request(method: str, **kwargs: Any) -> Any:
        calls.append(method)
        raise aiohttp.ClientConnectionError('connection reset')

    session.request = broken_request

    with pytest.raises(RemnaWaveTransientError):
        await api.create_infra_billing_history('p', 850.0, datetime(2026, 11, 22, 9, 0, tzinfo=UTC))

    assert calls == ['POST']


async def test_other_requests_still_retry_transient_status(_no_real_sleep: list[float]) -> None:
    from tests.external.test_remnawave_3_0_0 import _api_with_session, _FakeResponse

    api, session = _api_with_session(
        _FakeResponse(503, '{"message":"busy"}'), _FakeResponse(200, '{"response":{"records":[{"uuid":"h1"}]}}')
    )

    assert await api.get_infra_billing_history() == [{'uuid': 'h1'}]
    assert len(session.calls) == 2
