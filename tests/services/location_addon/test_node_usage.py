"""Учёт трафика опции по списку нод опции: сумма по всем, чужие ноды не считаются."""

from contextlib import asynccontextmanager
from datetime import date

import pytest

from app.config import settings
from app.services import remnawave_service
from app.services.location_addon import service as loc_addon

from .conftest import NODE


class FakeApi:
    def __init__(self, nodes):
        self.nodes = nodes
        self.calls = []

    async def get_bandwidth_stats_nodes_usage(self, node_uuids, start, end):
        self.calls.append((node_uuids, start, end))
        return {'nodes': self.nodes}


@pytest.fixture
def fake_api(monkeypatch):
    api = FakeApi(
        [
            {'uuid': 'a', 'users': [{'id': 3, 'totalBytes': 100}]},
            {'uuid': 'b', 'users': [{'id': 3, 'totalBytes': 50}, {'id': 4, 'totalBytes': 7}]},
            {'uuid': 'x', 'users': [{'id': 3, 'totalBytes': 999}]},
        ]
    )

    class FakeService:
        @asynccontextmanager
        async def get_api_client(self):
            yield api

    monkeypatch.setattr(remnawave_service, 'RemnaWaveService', FakeService)
    return api


def test_addon_node_uuids_parses_list(monkeypatch):
    monkeypatch.setattr(settings, 'LOCATION_ADDON_NODE_UUID', ' a , b,,c ')
    assert loc_addon.addon_node_uuids() == ['a', 'b', 'c']


def test_addon_node_uuids_single_value():
    assert loc_addon.addon_node_uuids() == [NODE]


def test_not_configured_without_nodes(monkeypatch):
    monkeypatch.setattr(settings, 'LOCATION_ADDON_NODE_UUID', ' , ')
    assert loc_addon.is_configured() is False


@pytest.mark.asyncio
async def test_fetch_node_usage_sums_all_addon_nodes(monkeypatch, fake_api):
    monkeypatch.setattr(settings, 'LOCATION_ADDON_NODE_UUID', 'a,b')
    day = date(2026, 12, 13)
    assert await loc_addon.fetch_node_usage(day, day) == {3: 150, 4: 7}
    assert fake_api.calls == [(['a', 'b'], '2026-12-13', '2026-12-13')]
