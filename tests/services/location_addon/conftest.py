from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from app.config import settings
from app.database.models import Base, Subscription, User
from tests.fixtures.sqlite_memory import memory_session


SQUAD = '11111111-1111-4111-8111-111111111111'
NODE = '22222222-2222-4222-8222-222222222222'
USER_ID = 7
SUB_ID = 70
PANEL_ID = 3
GB = 1024**3


@pytest.fixture(autouse=True)
def locaddon_settings(monkeypatch):
    monkeypatch.setattr(settings, 'LOCATION_ADDON_ENABLED', True)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_SQUAD_UUID', SQUAD)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_NODE_UUID', NODE)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_PRICE_KOPEKS', 10000)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_PERIOD_DAYS', 30)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_TRAFFIC_GB', 50)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_TOPUP_GB', 20)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_TOPUP_PRICE_KOPEKS', 5000)
    monkeypatch.setattr(settings, 'LOCATION_ADDON_WARN_PERCENT', 80)
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', False)


@pytest_asyncio.fixture
async def db(monkeypatch):
    async with memory_session(monkeypatch, list(Base.metadata.sorted_tables)) as session:
        yield session


async def seed(db, *, balance: int = 20000, sub_status: str = 'active', is_trial: bool = False, days: int = 20):
    now = datetime.now(UTC)
    user = User(
        id=USER_ID,
        telegram_id=555000777,
        first_name='U',
        status='active',
        language='ru',
        balance_kopeks=balance,
        remnawave_id=PANEL_ID,
        created_at=now,
    )
    subscription = Subscription(
        id=SUB_ID,
        user_id=USER_ID,
        status=sub_status,
        is_trial=is_trial,
        start_date=now - timedelta(days=5),
        end_date=now + timedelta(days=days),
        traffic_limit_gb=0,
        traffic_used_gb=0.0,
        device_limit=3,
        connected_squads=['default-squad'],
    )
    db.add_all([user, subscription])
    await db.commit()
    return user, subscription
