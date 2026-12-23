import dataclasses
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError

from app.external.remnawave_api import InfraBillingNode, RemnaWaveAPIError
from app.services.infra_billing.autorecord_service import InfraBillingAutorecordService
from app.services.infra_billing.store import PriceRow, RecordRow
from app.utils.cbr_rates import CbrRateUnavailable


ACTIVE_STATUSES = ('pending', 'posting', 'recorded')


class MemoryInfraBillingStore:
    """Фейк хранилища для тестов сервиса автозаписи."""

    def __init__(self) -> None:
        self.prices: dict[str, PriceRow] = {}
        self.records: dict[int, RecordRow] = {}
        self._next_id = 1

    async def get_price(self, uuid: str) -> PriceRow | None:
        return self.prices.get(uuid)

    async def upsert_seen(self, uuid: str, label: str, next_billing_at: datetime) -> None:
        now = datetime.now(UTC)
        old = self.prices.get(uuid)
        if old is None:
            self.prices[uuid] = PriceRow(uuid, label, None, None, next_billing_at, now)
        else:
            self.prices[uuid] = dataclasses.replace(
                old, label=label, last_seen_next_billing_at=next_billing_at, updated_at=now
            )

    async def set_price(self, uuid: str, amount: Decimal, currency: str) -> None:
        old = self.prices.get(uuid)
        if old is None:
            raise LookupError(f'нет строки цены для {uuid}')
        self.prices[uuid] = dataclasses.replace(old, amount=amount, currency=currency, updated_at=datetime.now(UTC))

    async def add_record(self, **fields: Any) -> int:
        record_id = self._next_id
        self._next_id += 1
        now = datetime.now(UTC)
        defaults: dict[str, Any] = {
            'history_uuid': None,
            'source_amount': None,
            'source_currency': None,
            'fx_rate': None,
            'amount_rub': None,
        }
        row = RecordRow(id=record_id, created_at=now, updated_at=now, **{**defaults, **fields})
        if row.status in ACTIVE_STATUSES and await self.has_active_record(
            row.billing_node_uuid, row.new_next_billing_at
        ):
            raise IntegrityError('uq_infra_billing_records_active', None, Exception('duplicate'))
        self.records[record_id] = row
        return record_id

    async def get_record(self, record_id: int) -> RecordRow | None:
        return self.records.get(record_id)

    async def update_record(self, record_id: int, **fields: Any) -> None:
        if record_id not in self.records:
            raise LookupError(f'нет записи {record_id}')
        values = {**fields, 'updated_at': datetime.now(UTC)}
        self.records[record_id] = dataclasses.replace(self.records[record_id], **values)

    async def list_records(self, status: str) -> list[RecordRow]:
        return sorted((r for r in self.records.values() if r.status == status), key=lambda r: r.id)

    async def has_active_record(self, uuid: str, new_next_billing_at: datetime) -> bool:
        return any(
            r.billing_node_uuid == uuid and r.new_next_billing_at == new_next_billing_at and r.status in ACTIVE_STATUSES
            for r in self.records.values()
        )


@pytest.fixture
def memory_store() -> MemoryInfraBillingStore:
    return MemoryInfraBillingStore()


AUTORECORD_NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)


def _iso_z(value: datetime) -> str:
    return value.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%S.000Z')


class FakeApi:
    def __init__(self, nodes: list[InfraBillingNode]) -> None:
        self.nodes = nodes
        self.history: list[dict] = []
        self.posts: list[tuple[str, float, datetime]] = []
        self.deletes: list[str] = []
        self.fail_post = False
        self.fail_delete = False
        self.post_extra_copies = 0
        self._history_seq = 0

    async def get_infra_billing_nodes(self) -> list[InfraBillingNode]:
        return list(self.nodes)

    async def get_infra_billing_history(self, size: int = 50) -> list[dict]:
        return self.history[:size]

    async def create_infra_billing_history(self, provider_uuid: str, amount: float, billed_at: datetime) -> list[dict]:
        self.posts.append((provider_uuid, amount, billed_at))
        if self.fail_post:
            raise RuntimeError('panel down')
        for _ in range(1 + self.post_extra_copies):
            self._history_seq += 1
            self.history.insert(
                0,
                {
                    'uuid': f'h-{self._history_seq}',
                    'providerUuid': provider_uuid,
                    'amount': amount,
                    'billedAt': _iso_z(billed_at),
                },
            )
        return self.history[:50]

    async def update_infra_billing_nodes_date(self, uuids: list[str], next_billing_at: datetime) -> None:
        self.nodes = [
            dataclasses.replace(n, next_billing_at=next_billing_at) if n.uuid in uuids else n for n in self.nodes
        ]

    async def delete_infra_billing_history(self, history_uuid: str) -> None:
        self.deletes.append(history_uuid)
        if self.fail_delete:
            raise RemnaWaveAPIError('panel down', 500)
        if all(record.get('uuid') != history_uuid for record in self.history):
            raise RemnaWaveAPIError('Infra billing history record not found', 404)
        self.history = [record for record in self.history if record.get('uuid') != history_uuid]


class AutorecordHarness:
    """Сервис автозаписи с фейковым API, фиксированными часами и копилкой сообщений."""

    def __init__(
        self,
        store: MemoryInfraBillingStore,
        nodes: list[InfraBillingNode],
        rate: Decimal = Decimal('81.2345'),
        rate_error: bool = False,
    ) -> None:
        self.store = store
        self.api = FakeApi(nodes)
        self.messages: list[tuple[str, object]] = []
        self.rate_calls: list[date] = []
        self.now = AUTORECORD_NOW
        self._rate = rate
        self.rate_error = rate_error

        @asynccontextmanager
        async def api_factory():
            yield self.api

        async def notifier(text, keyboard):
            self.messages.append((text, keyboard))

        async def rate_provider(on: date) -> Decimal:
            self.rate_calls.append(on)
            if self.rate_error:
                raise CbrRateUnavailable('нет курса')
            return self._rate

        self.service = InfraBillingAutorecordService(
            store=store,
            api_factory=api_factory,
            notifier=notifier,
            rate_provider=rate_provider,
            clock=lambda: self.now,
        )

    def set_node_date(self, next_at: datetime, uuid: str = 'b1') -> None:
        self.api.nodes = [
            dataclasses.replace(n, next_billing_at=next_at) if n.uuid == uuid else n for n in self.api.nodes
        ]


@pytest.fixture
def make_harness(memory_store: MemoryInfraBillingStore):
    def factory(nodes: list[InfraBillingNode], **kwargs: Any) -> AutorecordHarness:
        return AutorecordHarness(memory_store, nodes, **kwargs)

    return factory
