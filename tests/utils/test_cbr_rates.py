from datetime import date
from decimal import Decimal

import pytest

from app.utils import cbr_rates
from app.utils.cbr_rates import CbrRateUnavailable, get_cbr_usd_rate


@pytest.fixture(autouse=True)
def _clear_cache():
    cbr_rates._cache.clear()
    yield
    cbr_rates._cache.clear()


def _payload(value, nominal=1):
    return {'Valute': {'USD': {'Value': value, 'Nominal': nominal}}}


@pytest.mark.asyncio
async def test_rate_for_weekday(monkeypatch):
    async def fake(day):
        return _payload(81.2345)

    monkeypatch.setattr(cbr_rates, '_fetch_archive_json', fake)
    assert await get_cbr_usd_rate(date(2026, 11, 20)) == Decimal('81.2345')


@pytest.mark.asyncio
async def test_rate_steps_back_over_weekend(monkeypatch):
    calls = []

    async def fake(day):
        calls.append(day)
        return _payload(80.5) if day == date(2026, 11, 20) else None

    monkeypatch.setattr(cbr_rates, '_fetch_archive_json', fake)
    assert await get_cbr_usd_rate(date(2026, 11, 22)) == Decimal('80.5')
    assert calls == [date(2026, 11, 22), date(2026, 11, 21), date(2026, 11, 20)]


@pytest.mark.asyncio
async def test_rate_unavailable_raises_not_fallback(monkeypatch):
    async def boom(day):
        raise OSError('network down')

    monkeypatch.setattr(cbr_rates, '_fetch_archive_json', boom)
    with pytest.raises(CbrRateUnavailable):
        await get_cbr_usd_rate(date(2026, 11, 20))

    async def none(day):
        return None

    monkeypatch.setattr(cbr_rates, '_fetch_archive_json', none)
    with pytest.raises(CbrRateUnavailable):
        await get_cbr_usd_rate(date(2026, 11, 20))


@pytest.mark.asyncio
async def test_rate_out_of_bounds_raises(monkeypatch):
    async def fake(day):
        return _payload(0.5)

    monkeypatch.setattr(cbr_rates, '_fetch_archive_json', fake)
    with pytest.raises(CbrRateUnavailable):
        await get_cbr_usd_rate(date(2026, 11, 20))


@pytest.mark.asyncio
async def test_rate_cached_by_date(monkeypatch):
    calls = []

    async def fake(day):
        calls.append(day)
        return _payload(81.0)

    monkeypatch.setattr(cbr_rates, '_fetch_archive_json', fake)
    await get_cbr_usd_rate(date(2026, 11, 20))
    await get_cbr_usd_rate(date(2026, 11, 20))
    assert len(calls) == 1
