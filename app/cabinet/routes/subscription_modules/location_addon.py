"""Опция «Премиум-локация» в кабинете.

GET   /subscription/location-addon
POST  /subscription/location-addon/purchase
POST  /subscription/location-addon/topup
PATCH /subscription/location-addon/autopay
"""

from __future__ import annotations

from datetime import datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query as QueryParam, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import LocationAddon, Subscription, User
from app.services.location_addon import cart as locaddon_cart, service as loc_addon

from ...dependencies import get_cabinet_db, get_current_cabinet_user
from .helpers import resolve_subscription


logger = structlog.get_logger(__name__)

router = APIRouter()


class LocationAddonState(BaseModel):
    status: str
    running: bool
    used_bytes: int
    limit_bytes: int
    end_date: datetime | None
    autopay: bool
    paused: bool = False
    paused_remaining_seconds: int | None = None


class LocationAddonResponse(BaseModel):
    available: bool
    eligible: bool
    price_kopeks: int
    period_days: int
    traffic_gb: int
    topup_gb: int
    topup_price_kopeks: int
    subscription_end_date: datetime | None
    addon: LocationAddonState | None


class LocationAddonAutopayRequest(BaseModel):
    enabled: bool


def _state(subscription: Subscription | None, addon: LocationAddon | None) -> LocationAddonResponse:
    addon_state = None
    if addon is not None:
        addon_state = LocationAddonState(
            status=addon.status,
            running=loc_addon.is_running(addon),
            used_bytes=int(addon.used_bytes or 0),
            limit_bytes=loc_addon.limit_bytes(addon),
            end_date=addon.end_date,
            autopay=bool(addon.autopay),
            paused=loc_addon.is_paused(addon),
            paused_remaining_seconds=addon.paused_remaining_seconds if loc_addon.is_paused(addon) else None,
        )
    return LocationAddonResponse(
        available=loc_addon.is_configured(),
        eligible=loc_addon.subscription_eligible(subscription),
        price_kopeks=loc_addon.price_kopeks(),
        period_days=loc_addon.period_days(),
        traffic_gb=loc_addon.traffic_gb(),
        topup_gb=loc_addon.topup_gb(),
        topup_price_kopeks=loc_addon.topup_price_kopeks(),
        subscription_end_date=subscription.end_date if subscription is not None else None,
        addon=addon_state,
    )


async def _subscription_or_404(db: AsyncSession, user: User, subscription_id: int | None) -> Subscription:
    subscription = await resolve_subscription(db, user, subscription_id)
    if subscription is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='No subscription found')
    return subscription


async def _raise_for(outcome: loc_addon.BuyOutcome, *, user_id: int, subscription_id: int, cart_mode: str) -> None:
    if outcome.result == loc_addon.BuyResult.INSUFFICIENT_FUNDS:
        # После пополнения общая автопокупка доведёт покупку до конца
        await locaddon_cart.save_cart(user_id, subscription_id, cart_mode, source='cabinet')
        missing = outcome.missing_kopeks
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                'code': 'insufficient_funds',
                'message': f'Недостаточно средств. Не хватает {settings.format_price(missing, round_kopeks=False)}',
                'missing_amount': missing,
                'cart_saved': True,
                'cart_mode': cart_mode,
            },
        )
    if outcome.result == loc_addon.BuyResult.UNAVAILABLE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={'code': 'unavailable', 'message': 'Опция временно недоступна'},
        )
    if outcome.result == loc_addon.BuyResult.NOT_ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={'code': 'not_eligible', 'message': 'Нужна активная платная подписка'},
        )


async def _notify_admins(user: User, text: str) -> None:
    if not getattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False):
        return
    try:
        from app.bot_factory import create_bot
        from app.services.admin_notification_service import AdminNotificationService, NotificationCategory

        bot = create_bot()
        try:
            await AdminNotificationService(bot).send_admin_notification(text, category=NotificationCategory.ADDONS)
        finally:
            await bot.session.close()
    except Exception as error:
        logger.warning('Премиум-локация: не удалось уведомить админов', user_id=user.id, error=error)


def _who(user: User) -> str:
    name = f'@{user.username}' if user.username else (user.email or user.full_name or str(user.id))
    return f'{name} (id {user.id})'


def _restricted(user: User) -> None:
    if getattr(user, 'restriction_subscription', False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Subscription purchases are restricted for this account',
        )


@router.get('/location-addon', response_model=LocationAddonResponse)
async def get_location_addon(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = QueryParam(None, description='Subscription ID for multi-tariff'),
):
    subscription = await resolve_subscription(db, user, subscription_id)
    addon = await loc_addon.get_addon(db, subscription.id) if subscription is not None else None
    return _state(subscription, addon)


@router.post('/location-addon/purchase', response_model=LocationAddonResponse)
async def purchase_location_addon(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = QueryParam(None, description='Subscription ID for multi-tariff'),
):
    _restricted(user)
    subscription = await _subscription_or_404(db, user, subscription_id)
    outcome = await loc_addon.purchase(db, user, subscription)
    await _raise_for(outcome, user_id=user.id, subscription_id=subscription.id, cart_mode=locaddon_cart.CART_MODE_BUY)
    if outcome.result == loc_addon.BuyResult.OK:
        await locaddon_cart.clear_cart(user.id, subscription.id)
        await _notify_admins(
            user,
            f'💎 <b>Премиум-локация куплена (кабинет)</b>\n{_who(user)}, {settings.format_price(loc_addon.price_kopeks())}',
        )
    return _state(subscription, outcome.addon)


@router.post('/location-addon/topup', response_model=LocationAddonResponse)
async def topup_location_addon(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = QueryParam(None, description='Subscription ID for multi-tariff'),
):
    _restricted(user)
    subscription = await _subscription_or_404(db, user, subscription_id)
    outcome = await loc_addon.buy_topup(db, user, subscription)
    await _raise_for(outcome, user_id=user.id, subscription_id=subscription.id, cart_mode=locaddon_cart.CART_MODE_TOPUP)
    await locaddon_cart.clear_cart(user.id, subscription.id)
    await _notify_admins(
        user,
        f'💎 <b>Премиум-локация: +{loc_addon.topup_gb()} ГБ (кабинет)</b>\n{_who(user)}, '
        f'{settings.format_price(loc_addon.topup_price_kopeks())}',
    )
    return _state(subscription, outcome.addon)


@router.patch('/location-addon/autopay', response_model=LocationAddonResponse)
async def set_location_addon_autopay(
    request: LocationAddonAutopayRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = QueryParam(None, description='Subscription ID for multi-tariff'),
):
    subscription = await _subscription_or_404(db, user, subscription_id)
    addon = await loc_addon.set_autopay(db, subscription.id, request.enabled)
    if addon is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={'code': 'not_active', 'message': 'Опция не подключена'},
        )
    return _state(subscription, addon)
