from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import InfraBillingNodePrice, InfraBillingRecord
from app.services.infra_billing import store as store_module
from app.services.infra_billing.store import SqlInfraBillingStore
from tests.fixtures.postgres_db import postgres_engine
from tests.services.infra_billing.conftest import MemoryInfraBillingStore


NODE = '11111111-1111-1111-1111-111111111111'
PROVIDER = '22222222-2222-2222-2222-222222222222'
OLD = datetime(2026, 11, 1, tzinfo=UTC)
NEW = datetime(2026, 12, 1, tzinfo=UTC)


def _record_fields(**over):
    base = {
        'billing_node_uuid': NODE,
        'provider_uuid': PROVIDER,
        'label': 'NODE-1',
        'status': 'pending',
        'months': 1,
        'paid_on': date(2026, 11, 22),
        'old_next_billing_at': OLD,
        'new_next_billing_at': NEW,
    }
    base.update(over)
    return base


pytestmark = pytest.mark.parametrize(
    'store_kind',
    [
        pytest.param('memory', id='memory'),
        pytest.param('sql', id='sql', marks=pytest.mark.postgres),
    ],
)


@pytest.fixture
def pg_dsn(request, store_kind):
    """Синхронная фикстура: схема строится вне цикла событий теста."""
    if store_kind != 'sql':
        return None
    return request.getfixturevalue('postgres_database')


@pytest_asyncio.fixture
async def store(store_kind, pg_dsn, monkeypatch):
    if store_kind == 'memory':
        yield MemoryInfraBillingStore()
        return
    tables = [InfraBillingNodePrice.__table__, InfraBillingRecord.__table__]
    async with postgres_engine(pg_dsn, tables) as engine:
        maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        monkeypatch.setattr(store_module, 'AsyncSessionLocal', maker)
        yield SqlInfraBillingStore()


async def test_upsert_seen_then_get_price(store):
    assert await store.get_price(NODE) is None
    await store.upsert_seen(NODE, 'NODE-1', OLD)
    row = await store.get_price(NODE)
    assert row.label == 'NODE-1'
    assert row.amount is None
    assert row.last_seen_next_billing_at == OLD

    await store.upsert_seen(NODE, 'NL-1b', NEW)
    row = await store.get_price(NODE)
    assert row.label == 'NL-1b'
    assert row.last_seen_next_billing_at == NEW


async def test_set_price(store):
    await store.upsert_seen(NODE, 'NODE-1', OLD)
    await store.set_price(NODE, Decimal('12.50'), 'USD')
    row = await store.get_price(NODE)
    assert row.amount == Decimal('12.50')
    assert row.currency == 'USD'


async def test_add_record_then_get_and_update(store):
    record_id = await store.add_record(**_record_fields())
    row = await store.get_record(record_id)
    assert row.status == 'pending'
    assert row.months == 1
    assert row.history_uuid is None

    await store.update_record(record_id, status='recorded', history_uuid='abc')
    row = await store.get_record(record_id)
    assert row.status == 'recorded'
    assert row.history_uuid == 'abc'
    assert [r.id for r in await store.list_records('recorded')] == [record_id]
    assert await store.list_records('pending') == []
    assert await store.get_record(999999) is None


async def test_has_active_record(store):
    record_id = await store.add_record(**_record_fields(status='recorded'))
    assert await store.has_active_record(NODE, NEW) is True
    assert await store.has_active_record(NODE, OLD) is False

    await store.update_record(record_id, status='cancelled')
    assert await store.has_active_record(NODE, NEW) is False


async def test_active_record_unique(store):
    await store.add_record(**_record_fields(status='recorded'))
    with pytest.raises(IntegrityError):
        await store.add_record(**_record_fields(status='pending'))
    await store.add_record(**_record_fields(status='cancelled'))


async def test_unknown_ids_raise_lookup_error(store):
    with pytest.raises(LookupError):
        await store.update_record(999999, status='cancelled')
    with pytest.raises(LookupError):
        await store.set_price(NODE, Decimal('1.00'), 'RUB')


async def test_update_record_caller_updated_at_does_not_crash(store):
    record_id = await store.add_record(**_record_fields())
    await store.update_record(record_id, status='posting', updated_at=OLD)
    row = await store.get_record(record_id)
    assert row.status == 'posting'
    assert row.updated_at > OLD
