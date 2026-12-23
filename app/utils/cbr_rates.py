from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

import aiohttp
import structlog


logger = structlog.get_logger(__name__)

_ARCHIVE_URL = 'https://www.cbr-xml-daily.ru/archive/{y:04d}/{m:02d}/{d:02d}/daily_json.js'
_MAX_STEPS = 10
_TIMEOUT_SECONDS = 10
_MIN_RATE = Decimal(30)
_MAX_RATE = Decimal(300)

# Архив неизменен, поэтому кэш без TTL
_cache: dict[date, Decimal] = {}


class CbrRateUnavailable(Exception):
    """Курс ЦБ на дату получить не удалось; подставлять выдуманный нельзя."""


async def _fetch_archive_json(day: date) -> dict | None:
    """JSON архива ЦБ на день; None — на этот день курс не опубликован (404)."""
    url = _ARCHIVE_URL.format(y=day.year, m=day.month, d=day.day)
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url) as response:
        if response.status == 404:
            return None
        if response.status != 200:
            raise CbrRateUnavailable(f'ЦБ ответил HTTP {response.status} на {day}')
        return await response.json(content_type=None)


def _extract_usd_rate(payload: dict, day: date) -> Decimal:
    try:
        usd = payload['Valute']['USD']
        rate = Decimal(str(usd['Value'])) / Decimal(str(usd['Nominal']))
    except (KeyError, TypeError, InvalidOperation, ZeroDivisionError) as error:
        raise CbrRateUnavailable(f'Невалидный ответ ЦБ на {day}') from error
    if not _MIN_RATE <= rate <= _MAX_RATE:
        raise CbrRateUnavailable(f'Курс USD {rate} на {day} вне допустимых границ')
    return rate


async def get_cbr_usd_rate(on: date) -> Decimal:
    """Курс USD/RUB ЦБ на дату; на выходные и праздники берёт ближайший прошлый день."""
    if on in _cache:
        return _cache[on]

    for step in range(_MAX_STEPS + 1):
        day = on - timedelta(days=step)
        try:
            payload = await _fetch_archive_json(day)
        except CbrRateUnavailable:
            raise
        except Exception as error:
            raise CbrRateUnavailable(f'Не удалось получить курс ЦБ на {day}: {error}') from error
        if payload is None:
            continue
        rate = _extract_usd_rate(payload, day)
        _cache[on] = rate
        logger.info('Курс ЦБ USD/RUB', requested=str(on), rate_day=str(day), rate=str(rate))
        return rate

    raise CbrRateUnavailable(f'Нет курса ЦБ за {_MAX_STEPS} дней до {on}')
