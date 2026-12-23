"""Опция «Премиум-локация» из сохранённой корзины: покупка после пополнения.

Если денег на опцию не хватило, пополнение само по себе покупку не завершает:
человек считает, что купил, а деньги лежат на балансе. Поэтому нехватка кладёт
корзину с меткой намерения, как докупка трафика, и общая автопокупка после
пополнения доводит покупку до конца.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from app.config import settings
from app.localization.texts import get_texts
from app.services.location_addon import service as loc_addon
from app.utils.timezone import format_local_datetime


if TYPE_CHECKING:
    from aiogram import Bot
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.database.models import User


logger = structlog.get_logger(__name__)

CART_MODE_BUY = 'location_addon'
CART_MODE_TOPUP = 'location_addon_topup'
CART_MODES = frozenset({CART_MODE_BUY, CART_MODE_TOPUP})


def _price(mode: str) -> int:
    return loc_addon.price_kopeks() if mode == CART_MODE_BUY else loc_addon.topup_price_kopeks()


async def save_cart(user_id: int, subscription_id: int, mode: str, *, source: str) -> None:
    """Запомнить покупку, на которую не хватило денег. Ошибку Redis только логируем."""
    from app.services.user_cart_service import user_cart_service

    description = (
        f'Премиум-локация на {loc_addon.period_days()} дн.'
        if mode == CART_MODE_BUY
        else f'Премиум-локация: +{loc_addon.topup_gb()} ГБ'
    )
    try:
        await user_cart_service.save_user_cart(
            user_id,
            {
                'cart_mode': mode,
                'return_to_cart': True,
                'subscription_id': subscription_id,
                'price_kopeks': _price(mode),
                'source': source,
                'description': description,
            },
        )
    except Exception as error:
        logger.warning('Премиум-локация: не удалось сохранить корзину', user_id=user_id, mode=mode, error=error)


async def clear_cart(user_id: int, subscription_id: int) -> None:
    """Купили напрямую — забыть корзину опции, иначе следующее пополнение купит ещё раз."""
    from app.services.user_cart_service import user_cart_service

    def _ours(cart: dict | None) -> bool:
        return bool(cart) and (cart.get('cart_mode') or cart.get('mode')) in CART_MODES

    try:
        if _ours(await user_cart_service.get_subscription_cart(user_id, subscription_id)):
            await user_cart_service.delete_subscription_cart(user_id, subscription_id)
        global_cart = await user_cart_service.get_user_cart(user_id)
        if _ours(global_cart) and str(global_cart.get('subscription_id')) == str(subscription_id):
            await user_cart_service.delete_global_cart_only(user_id)
    except Exception as error:
        logger.warning('Премиум-локация: не удалось очистить корзину', user_id=user_id, error=error)


async def complete_from_cart(db: AsyncSession, user: User, cart_data: dict, *, bot: Bot | None = None) -> bool:
    """Купить опцию или +ГБ из корзины. Нехватка денег оставляет корзину до следующего пополнения."""
    from app.database.crud.user import get_user_by_id
    from app.services.subscription_auto_purchase_service import _delete_cart_for_subscription

    mode = cart_data.get('cart_mode') or cart_data.get('mode')
    try:
        subscription_id = int(cart_data.get('subscription_id'))
    except (TypeError, ValueError):
        subscription_id = None

    # Пользователь из вебхука оплаты приходит без подписок; синку с панелью нужен тариф.
    fresh = await get_user_by_id(db, user.id)
    subscription = next((s for s in (fresh.subscriptions if fresh else []) if s.id == subscription_id), None)
    if mode not in CART_MODES or subscription is None:
        logger.warning(
            'Премиум-локация: корзина без подписки', user_id=user.id, mode=mode, subscription_id=subscription_id
        )
        await _delete_cart_for_subscription(user.id, cart_data)
        return False

    buy = loc_addon.purchase if mode == CART_MODE_BUY else loc_addon.buy_topup
    outcome = await buy(db, fresh, subscription)
    if outcome.result == loc_addon.BuyResult.INSUFFICIENT_FUNDS:
        logger.info(
            'Премиум-локация: после пополнения всё ещё не хватает', user_id=user.id, missing=outcome.missing_kopeks
        )
        return False
    await _delete_cart_for_subscription(user.id, cart_data)
    if outcome.result != loc_addon.BuyResult.OK:
        logger.info('Премиум-локация: корзина больше не нужна', user_id=user.id, mode=mode, result=outcome.result)
        return False

    await _notify(fresh, mode, outcome.addon, bot=bot)
    return True


async def _notify(user: User, mode: str, addon, *, bot: Bot | None) -> None:
    from app.services.location_addon.usage_service import _gb_text, location_addon_usage_service

    texts = get_texts(user.language)
    price = settings.format_price(_price(mode))
    end_date = format_local_datetime(addon.end_date, '%d.%m.%Y')
    if mode == CART_MODE_BUY:
        key, values = 'FORK_LOCADDON_AUTO_BOUGHT', {'price': price, 'gb': loc_addon.traffic_gb(), 'end_date': end_date}
        admin_title = '💎 <b>Премиум-локация куплена</b>'
    else:
        key = 'FORK_LOCADDON_AUTO_TOPUP'
        values = {
            'price': price,
            'gb': loc_addon.topup_gb(),
            'left': _gb_text(texts, loc_addon.remaining_bytes(addon)),
            'end_date': end_date,
        }
        admin_title = f'💎 <b>Премиум-локация: +{loc_addon.topup_gb()} ГБ</b>'

    await location_addon_usage_service.notify_user(user, key, values, bot=bot)

    if bot is None:
        return
    try:
        from app.services.admin_notification_service import AdminNotificationService, NotificationCategory

        who = f'@{user.username}' if user.username else (user.full_name or str(user.telegram_id or user.email))
        await AdminNotificationService(bot).send_admin_notification(
            f'{admin_title}\n{who} (id {user.id}), {price} — после пополнения',
            category=NotificationCategory.ADDONS,
        )
    except Exception as error:
        logger.warning('Премиум-локация: не удалось уведомить админов', error=error)
