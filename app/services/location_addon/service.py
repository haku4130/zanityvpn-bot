"""Опция «Премиум-локация»: покупка, докупка ГБ, выдача и снятие, применение сквада.

Опция живёт в ``location_addons`` (одна строка на подписку). Пока она активна,
в ``subscriptions.addon_squads`` лежит отдельный сквад, и синк отдаёт его панели
вместе с тарифными сквадами. Расход считает ``usage_service`` по ноде опции.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.user import lock_user_for_pricing, subtract_user_balance
from app.database.models import LocationAddon, Subscription, SubscriptionStatus, TransactionType, User


logger = structlog.get_logger(__name__)

GB = 1024**3

STATUS_ACTIVE = 'active'
STATUS_LIMITED = 'limited'
STATUS_EXPIRED = 'expired'
STATUS_REVOKED = 'revoked'
STATUS_PAUSED = 'paused'


class BuyResult(StrEnum):
    OK = 'ok'
    UNAVAILABLE = 'unavailable'
    ALREADY_ACTIVE = 'already_active'
    NOT_ACTIVE = 'not_active'
    INSUFFICIENT_FUNDS = 'insufficient_funds'


@dataclass(frozen=True)
class BuyOutcome:
    result: BuyResult
    addon: LocationAddon | None = None
    missing_kopeks: int = 0


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def is_configured() -> bool:
    return bool(settings.LOCATION_ADDON_ENABLED and settings.LOCATION_ADDON_SQUAD_UUID and addon_node_uuids())


def addon_node_uuids() -> list[str]:
    """ноды опции, по которым считается трафик опции: UUID через запятую."""
    return [part.strip() for part in (settings.LOCATION_ADDON_NODE_UUID or '').split(',') if part.strip()]


def price_kopeks() -> int:
    return max(0, int(settings.LOCATION_ADDON_PRICE_KOPEKS))


def topup_price_kopeks() -> int:
    return max(0, int(settings.LOCATION_ADDON_TOPUP_PRICE_KOPEKS))


def period_days() -> int:
    return max(1, int(settings.LOCATION_ADDON_PERIOD_DAYS))


def traffic_gb() -> int:
    return max(1, int(settings.LOCATION_ADDON_TRAFFIC_GB))


def topup_gb() -> int:
    return max(1, int(settings.LOCATION_ADDON_TOPUP_GB))


def warn_percent() -> int:
    return min(99, max(1, int(settings.LOCATION_ADDON_WARN_PERCENT)))


def subscription_eligible(subscription: Subscription | None, now: datetime | None = None) -> bool:
    """Опция продаётся только к живой платной подписке."""
    if subscription is None or subscription.is_trial:
        return False
    if subscription.status != SubscriptionStatus.ACTIVE.value:
        return False
    end = _utc(subscription.end_date)
    return end is not None and end > (now or datetime.now(UTC))


def limit_bytes(addon: LocationAddon) -> int:
    return max(0, int(addon.traffic_limit_gb or 0) + int(addon.extra_gb or 0)) * GB


def remaining_bytes(addon: LocationAddon) -> int:
    return max(0, limit_bytes(addon) - int(addon.used_bytes or 0))


def is_running(addon: LocationAddon | None, now: datetime | None = None) -> bool:
    """Срок идёт (локация может быть отключена только из-за лимита)."""
    if addon is None or addon.status not in (STATUS_ACTIVE, STATUS_LIMITED):
        return False
    end = _utc(addon.end_date)
    return end is not None and end > (now or datetime.now(UTC))


def is_paused(addon: LocationAddon | None) -> bool:
    return addon is not None and addon.status == STATUS_PAUSED


def used_total(addon: LocationAddon, window_bytes: int) -> int:
    """Итоговый расход: накопленное в прошлых окнах учёта плюс текущее окно."""
    return int(addon.used_offset_bytes or 0) + max(0, int(window_bytes))


def pause(addon: LocationAddon, subscription: Subscription, now: datetime) -> bool:
    """Заморозить остаток срока от min(now, конец подписки). False — опция кончилась раньше."""
    now = _utc(now)
    pause_start = now
    sub_end = _utc(subscription.end_date)
    if sub_end is not None and sub_end < now:
        pause_start = sub_end
    # Опция, выданная к уже закончившейся подписке, не получает срок до своего начала.
    period_start = _utc(addon.period_start)
    if period_start is not None and period_start > pause_start:
        pause_start = period_start
    end = _utc(addon.end_date)
    if end is None or pause_start >= end:
        return False
    addon.paused_at = pause_start
    addon.paused_remaining_seconds = int((end - pause_start).total_seconds())
    addon.status = STATUS_PAUSED
    addon.resume_notice_pending = False
    apply_addon_squads(subscription, addon, now)
    return True


def resume(addon: LocationAddon, subscription: Subscription, now: datetime) -> None:
    """Снять паузу: срок идёт с остатком; в другой день окно учёта трафика начинается заново."""
    now = _utc(now)
    paused_at = _utc(addon.paused_at)
    if paused_at is None or paused_at.date() != now.date():
        addon.used_offset_bytes = int(addon.used_bytes or 0)
        addon.period_start = now
        addon.baseline_bytes = 0
    addon.end_date = now + timedelta(seconds=int(addon.paused_remaining_seconds or 0))
    addon.status = STATUS_ACTIVE if remaining_bytes(addon) > 0 else STATUS_LIMITED
    addon.reminded_expiry = False
    addon.paused_at = None
    addon.paused_remaining_seconds = None
    addon.resume_notice_pending = True
    apply_addon_squads(subscription, addon, now)


async def resume_if_paused(
    db: AsyncSession, subscription: Subscription, now: datetime | None = None
) -> LocationAddon | None:
    """Снять паузу, если подписка снова живая. Без commit: коммитит вызывающий."""
    moment = now or datetime.now(UTC)
    addon = await get_addon(db, subscription.id, lock=True)
    if not is_paused(addon) or not subscription_eligible(subscription, moment):
        return None
    resume(addon, subscription, moment)
    return addon


def grants_squad(addon: LocationAddon | None, now: datetime | None = None) -> bool:
    return addon is not None and addon.status == STATUS_ACTIVE and is_running(addon, now)


def apply_addon_squads(subscription: Subscription, addon: LocationAddon | None, now: datetime | None = None) -> bool:
    """Привести ``subscription.addon_squads`` к состоянию опции. True — если поменялось."""
    want = (
        [settings.LOCATION_ADDON_SQUAD_UUID] if grants_squad(addon, now) and settings.LOCATION_ADDON_SQUAD_UUID else []
    )
    current = [s for s in (subscription.addon_squads or []) if s]
    if current == want:
        return False
    subscription.addon_squads = want
    return True


def panel_user_id(subscription: Subscription, user: User | None) -> int | None:
    if settings.is_multi_tariff_enabled():
        return getattr(subscription, 'remnawave_id', None)
    return getattr(user, 'remnawave_id', None) if user is not None else None


async def get_addon(db: AsyncSession, subscription_id: int, *, lock: bool = False) -> LocationAddon | None:
    query = select(LocationAddon).where(LocationAddon.subscription_id == subscription_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(query)).scalar_one_or_none()


async def fetch_node_usage(start: date, end: date) -> dict[int, int]:
    """Байты по пользователям панели на всех нодах опции за дни [start, end] включительно."""
    from app.services.remnawave_service import RemnaWaveService

    node_uuids = addon_node_uuids()
    wanted = set(node_uuids)
    async with RemnaWaveService().get_api_client() as api:
        data = await api.get_bandwidth_stats_nodes_usage(node_uuids, start.isoformat(), end.isoformat())
    usage: dict[int, int] = {}
    for node in (data or {}).get('nodes') or []:
        if node.get('uuid') not in wanted:
            continue
        for row in node.get('users') or []:
            try:
                user_id = int(row['id'])
                usage[user_id] = usage.get(user_id, 0) + int(row.get('totalBytes') or 0)
            except (KeyError, TypeError, ValueError):
                continue
    return usage


async def baseline_for(panel_id: int | None, moment: datetime) -> int:
    """Сколько пользователь уже накачал через ноды опции в день ``moment``: панель считает сутки целиком."""
    if not panel_id:
        return 0
    try:
        day = moment.date()
        return (await fetch_node_usage(day, day)).get(int(panel_id), 0)
    except Exception as error:
        logger.warning('Премиум-локация: не удалось взять базу трафика на начало периода', error=error)
        return 0


def start_period(
    addon: LocationAddon,
    *,
    now: datetime,
    baseline: int,
    source: str,
    days: int | None = None,
) -> None:
    addon.status = STATUS_ACTIVE
    addon.source = source
    addon.period_start = now
    addon.end_date = now + timedelta(days=days or period_days())
    addon.traffic_limit_gb = traffic_gb()
    addon.extra_gb = 0
    addon.baseline_bytes = max(0, int(baseline))
    addon.used_bytes = 0
    addon.usage_checked_at = None
    addon.warned_usage = False
    addon.reminded_expiry = False
    addon.paused_at = None
    addon.paused_remaining_seconds = None
    addon.used_offset_bytes = 0
    addon.resume_notice_pending = False


async def sync_panel(db: AsyncSession, subscription: Subscription) -> bool:
    """Отправить подписку в панель вместе со сквадами. Ошибку только логируем: синк повторит."""
    from app.services.subscription_service import SubscriptionService

    try:
        await SubscriptionService().update_remnawave_user(db, subscription, sync_squads=True)
        return True
    except Exception as error:
        logger.warning(
            'Премиум-локация: не удалось обновить пользователя в панели', subscription_id=subscription.id, error=error
        )
        return False


async def _locked_subscription(db: AsyncSession, subscription_id: int) -> Subscription:
    result = await db.execute(
        select(Subscription)
        .where(Subscription.id == subscription_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _abort(db: AsyncSession, *objects) -> None:
    """Откатить и снять блокировки. Rollback протухает всё в сессии, а вызывающий читает
    эти объекты синхронно (язык, экран опции), поэтому перечитываем их сразу."""
    await db.rollback()
    for obj in objects:
        if obj is not None:
            await db.refresh(obj)


async def purchase(
    db: AsyncSession, user: User, subscription: Subscription, *, now: datetime | None = None
) -> BuyOutcome:
    """Купить период опции с баланса. Списание, строка опции и сквад — одним коммитом."""
    moment = now or datetime.now(UTC)
    if not is_configured():
        return BuyOutcome(BuyResult.UNAVAILABLE)

    # Запрос к панели — до блокировок строк
    baseline = await baseline_for(panel_user_id(subscription, user), moment)
    locked_user = await lock_user_for_pricing(db, user.id)
    subscription = await _locked_subscription(db, subscription.id)
    if not subscription_eligible(subscription, moment):
        await _abort(db, user, subscription)
        return BuyOutcome(BuyResult.NOT_ACTIVE)

    addon = await get_addon(db, subscription.id, lock=True)
    if is_running(addon, moment) or is_paused(addon):
        await _abort(db, user, subscription, addon)
        return BuyOutcome(BuyResult.ALREADY_ACTIVE, addon)

    price = price_kopeks()
    if locked_user.balance_kopeks < price:
        missing = price - locked_user.balance_kopeks
        await _abort(db, user, subscription, addon)
        return BuyOutcome(BuyResult.INSUFFICIENT_FUNDS, addon, missing)

    if price > 0:
        charged = await subtract_user_balance(
            db,
            locked_user,
            price,
            f'Премиум-локация на {period_days()} дн.',
            create_transaction=True,
            transaction_type=TransactionType.SUBSCRIPTION_PAYMENT,
            commit=False,
        )
        if not charged:
            await _abort(db, user, subscription, addon)
            return BuyOutcome(BuyResult.INSUFFICIENT_FUNDS, addon, price)

    if addon is None:
        addon = LocationAddon(user_id=locked_user.id, subscription_id=subscription.id, autopay=True)
        db.add(addon)
    start_period(addon, now=moment, baseline=baseline, source='purchase')
    subscription = await _locked_subscription(db, subscription.id)
    apply_addon_squads(subscription, addon, moment)
    await db.commit()
    await db.refresh(addon)

    await sync_panel(db, subscription)
    logger.info('Премиум-локация: опция куплена', user_id=locked_user.id, subscription_id=subscription.id, price=price)
    return BuyOutcome(BuyResult.OK, addon)


async def buy_topup(
    db: AsyncSession, user: User, subscription: Subscription, *, now: datetime | None = None
) -> BuyOutcome:
    """Докупить ГБ к идущему периоду. Если локация отключена по лимиту — вернуть."""
    moment = now or datetime.now(UTC)
    if not is_configured():
        return BuyOutcome(BuyResult.UNAVAILABLE)

    # Порядок блокировок везде user → subscription → addon, иначе взаимоблокировка с продлением подписки
    locked_user = await lock_user_for_pricing(db, user.id)
    subscription = await _locked_subscription(db, subscription.id)
    addon = await get_addon(db, subscription.id, lock=True)
    if not (is_running(addon, moment) or is_paused(addon)):
        await _abort(db, user, subscription, addon)
        return BuyOutcome(BuyResult.NOT_ACTIVE, addon)

    price = topup_price_kopeks()
    if locked_user.balance_kopeks < price:
        missing = price - locked_user.balance_kopeks
        await _abort(db, user, subscription, addon)
        return BuyOutcome(BuyResult.INSUFFICIENT_FUNDS, addon, missing)

    if price > 0:
        charged = await subtract_user_balance(
            db,
            locked_user,
            price,
            f'Премиум-локация: +{topup_gb()} ГБ',
            create_transaction=True,
            transaction_type=TransactionType.SUBSCRIPTION_PAYMENT,
            commit=False,
        )
        if not charged:
            await _abort(db, user, subscription, addon)
            return BuyOutcome(BuyResult.INSUFFICIENT_FUNDS, addon, price)

    addon.extra_gb = int(addon.extra_gb or 0) + topup_gb()
    if addon.status == STATUS_LIMITED and remaining_bytes(addon) > 0:
        addon.status = STATUS_ACTIVE
    if int(addon.used_bytes or 0) < limit_bytes(addon) * warn_percent() // 100:
        addon.warned_usage = False
    changed = apply_addon_squads(subscription, addon, moment)
    await db.commit()
    await db.refresh(addon)

    if changed:
        await sync_panel(db, subscription)
    logger.info(
        'Премиум-локация: докуплен трафик', user_id=locked_user.id, subscription_id=subscription.id, gb=topup_gb()
    )
    return BuyOutcome(BuyResult.OK, addon)


async def set_autopay(db: AsyncSession, subscription_id: int, enabled: bool) -> LocationAddon | None:
    """Автопродление меняется, пока срок идёт или опция на паузе; иначе None без записи."""
    addon = await get_addon(db, subscription_id, lock=True)
    if not (is_running(addon) or is_paused(addon)):
        # Ничего не записано: commit снимает блокировку, не протухая объекты, как rollback.
        await db.commit()
        return None
    addon.autopay = bool(enabled)
    await db.commit()
    await db.refresh(addon)
    return addon


async def admin_grant(
    db: AsyncSession, subscription: Subscription, *, days: int | None = None, now: datetime | None = None
) -> LocationAddon:
    """Выдать опцию бесплатно: новый период без автопродления."""
    moment = now or datetime.now(UTC)
    user = await db.get(User, subscription.user_id)
    baseline = await baseline_for(panel_user_id(subscription, user), moment)
    subscription = await _locked_subscription(db, subscription.id)
    addon = await get_addon(db, subscription.id, lock=True)
    if addon is None:
        addon = LocationAddon(user_id=subscription.user_id, subscription_id=subscription.id)
        db.add(addon)
    start_period(addon, now=moment, baseline=baseline, source='admin', days=days)
    addon.autopay = False
    apply_addon_squads(subscription, addon, moment)
    await db.commit()
    await db.refresh(addon)
    await sync_panel(db, subscription)
    return addon


async def admin_revoke(db: AsyncSession, subscription: Subscription) -> LocationAddon | None:
    subscription = await _locked_subscription(db, subscription.id)
    addon = await get_addon(db, subscription.id, lock=True)
    if addon is None:
        await db.rollback()
        return None
    addon.status = STATUS_REVOKED
    addon.autopay = False
    changed = apply_addon_squads(subscription, addon)
    await db.commit()
    await db.refresh(addon)
    if changed:
        await sync_panel(db, subscription)
    return addon
