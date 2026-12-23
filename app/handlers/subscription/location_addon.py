"""Экран опции «Премиум-локация»: описание, покупка с баланса, докупка ГБ, автопродление."""

from datetime import UTC, datetime, timedelta

import structlog
from aiogram import Dispatcher, F, types
from aiogram.types import InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User
from app.keyboards.inline import get_insufficient_balance_keyboard
from app.localization.fork_text import fork_period
from app.localization.texts import get_texts
from app.services.location_addon import cart as locaddon_cart, service as loc_addon
from app.services.location_addon.texts import days_text, locaddon_text
from app.utils.photo_message import safe_edit_or_resend
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)


def format_gb(texts, value_bytes: int) -> str:
    gb = round(value_bytes / loc_addon.GB, 1)
    unit = texts.get('FORK_GB', '{n} ГБ')
    return unit.replace('{n}', f'{gb:g}') if '{n}' in unit else f'{gb:g} ГБ'


def _period(texts) -> str:
    try:
        return fork_period(texts, loc_addon.period_days())
    except Exception:
        return f'{loc_addon.period_days()} дн.'


def _subscription(db_user: User):
    if settings.is_multi_tariff_enabled():
        return None
    return db_user.subscription if db_user is not None else None


def build_screen(texts, subscription, addon) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    price = settings.format_price(loc_addon.price_kopeks())
    if loc_addon.is_running(addon) or loc_addon.is_paused(addon):
        autopay = (
            locaddon_text(texts, 'FORK_LOCADDON_AUTOPAY_ON', price=price)
            if addon.autopay
            else locaddon_text(texts, 'FORK_LOCADDON_AUTOPAY_OFF')
        )
        if loc_addon.is_paused(addon):
            text = locaddon_text(
                texts,
                'FORK_LOCADDON_STATUS_PAUSED',
                days=days_text(texts, int(addon.paused_remaining_seconds or 0)),
                left=format_gb(texts, loc_addon.remaining_bytes(addon)),
                autopay=autopay,
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=locaddon_text(texts, 'FORK_LOCADDON_EXTEND_SUB_BUTTON'),
                        callback_data='subscription_extend',
                    )
                ]
            )
        else:
            state_key = (
                'FORK_LOCADDON_STATE_ACTIVE'
                if addon.status == loc_addon.STATUS_ACTIVE
                else 'FORK_LOCADDON_STATE_LIMITED'
            )
            text = locaddon_text(
                texts,
                'FORK_LOCADDON_STATUS',
                state=locaddon_text(texts, state_key),
                used=format_gb(texts, int(addon.used_bytes or 0)),
                limit=format_gb(texts, loc_addon.limit_bytes(addon)),
                end_date=format_local_datetime(addon.end_date, '%d.%m.%Y'),
                autopay=autopay,
            )
        topup_style = 'success' if addon.status == loc_addon.STATUS_LIMITED else None
        rows.append(
            [
                InlineKeyboardButton(
                    text=locaddon_text(
                        texts,
                        'FORK_LOCADDON_TOPUP_BUTTON',
                        gb=loc_addon.topup_gb(),
                        price=settings.format_price(loc_addon.topup_price_kopeks()),
                    ),
                    callback_data='locaddon_topup_ask',
                    **({'style': topup_style} if topup_style else {}),
                )
            ]
        )
        if addon.autopay:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=locaddon_text(texts, 'FORK_LOCADDON_AUTOPAY_DISABLE_BUTTON'),
                        callback_data='locaddon_autopay_off',
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=locaddon_text(texts, 'FORK_LOCADDON_AUTOPAY_ENABLE_BUTTON'),
                        callback_data='locaddon_autopay_on',
                    )
                ]
            )
    else:
        text = locaddon_text(
            texts, 'FORK_LOCADDON_INTRO', price=price, period=_period(texts), gb=loc_addon.traffic_gb()
        )
        if loc_addon.subscription_eligible(subscription):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=locaddon_text(texts, 'FORK_LOCADDON_BUY_BUTTON', price=price),
                        callback_data='locaddon_buy',
                        style='success',
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text=locaddon_text(texts, 'FORK_LOCADDON_DETAILS_BUTTON'), callback_data='locaddon_details'
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=texts.BACK, callback_data='menu_subscription')])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_details(texts, subscription) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    if loc_addon.subscription_eligible(subscription):
        price = settings.format_price(loc_addon.price_kopeks())
        rows.append(
            [
                InlineKeyboardButton(
                    text=locaddon_text(texts, 'FORK_LOCADDON_BUY_BUTTON', price=price),
                    callback_data='locaddon_buy',
                    style='success',
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=texts.BACK, callback_data='locaddon_menu')])
    return locaddon_text(texts, 'FORK_LOCADDON_DETAILS'), InlineKeyboardMarkup(inline_keyboard=rows)


async def _guard(callback: types.CallbackQuery, db_user: User) -> bool:
    if isinstance(callback.message, InaccessibleMessage):
        await callback.answer()
        return False
    if not loc_addon.is_configured():
        await callback.answer(locaddon_text(get_texts(db_user.language), 'FORK_LOCADDON_UNAVAILABLE'), show_alert=True)
        return False
    return True


async def show_menu(callback: types.CallbackQuery, db_user: User, db: AsyncSession) -> None:
    if not await _guard(callback, db_user):
        return
    texts = get_texts(db_user.language)
    subscription = _subscription(db_user)
    addon = await loc_addon.get_addon(db, subscription.id) if subscription else None
    text, keyboard = build_screen(texts, subscription, addon)
    await safe_edit_or_resend(callback.message, text, reply_markup=keyboard)
    await callback.answer()


async def show_details(callback: types.CallbackQuery, db_user: User, db: AsyncSession) -> None:
    if not await _guard(callback, db_user):
        return
    text, keyboard = build_details(get_texts(db_user.language), _subscription(db_user))
    await safe_edit_or_resend(callback.message, text, reply_markup=keyboard)
    await callback.answer()


async def show_confirm(callback: types.CallbackQuery, db_user: User, db: AsyncSession) -> None:
    if not await _guard(callback, db_user):
        return
    texts = get_texts(db_user.language)
    subscription = _subscription(db_user)
    if not loc_addon.subscription_eligible(subscription):
        await callback.answer(locaddon_text(texts, 'FORK_LOCADDON_NOT_ELIGIBLE'), show_alert=True)
        return
    price = settings.format_price(loc_addon.price_kopeks())
    text = locaddon_text(texts, 'FORK_LOCADDON_CONFIRM', price=price, period=_period(texts), gb=loc_addon.traffic_gb())
    sub_end = subscription.end_date if subscription.end_date.tzinfo else subscription.end_date.replace(tzinfo=UTC)
    if sub_end < datetime.now(UTC) + timedelta(days=loc_addon.period_days()):
        warning = locaddon_text(
            texts,
            'FORK_LOCADDON_SUB_ENDS_FIRST',
            date=format_local_datetime(sub_end, '%d.%m.%Y'),
            period=_period(texts),
        )
        text = f'{text}\n\n{warning}'
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=locaddon_text(texts, 'FORK_LOCADDON_PAY_BUTTON', price=price),
                    callback_data='locaddon_buy_confirm',
                    style='success',
                )
            ],
            [InlineKeyboardButton(text=texts.BACK, callback_data='locaddon_menu')],
        ]
    )
    await safe_edit_or_resend(callback.message, text, reply_markup=keyboard)
    await callback.answer()


async def _notify_admins(callback: types.CallbackQuery, db_user: User, text: str) -> None:
    try:
        from app.services.admin_notification_service import AdminNotificationService, NotificationCategory

        await AdminNotificationService(callback.bot).send_admin_notification(text, category=NotificationCategory.ADDONS)
    except Exception as error:
        logger.warning('Премиум-локация: не удалось уведомить админов', error=error)


def _who(db_user: User) -> str:
    name = f'@{db_user.username}' if db_user.username else (db_user.full_name or str(db_user.telegram_id))
    return f'{name} (id {db_user.id})'


async def _insufficient(
    callback: types.CallbackQuery, db_user: User, missing: int, *, subscription_id: int, mode: str
) -> None:
    # После пополнения общая автопокупка доведёт покупку до конца
    await locaddon_cart.save_cart(db_user.id, subscription_id, mode, source='bot')
    texts = get_texts(db_user.language)
    await safe_edit_or_resend(
        callback.message,
        locaddon_text(texts, 'FORK_LOCADDON_INSUFFICIENT', missing=settings.format_price(missing)),
        reply_markup=get_insufficient_balance_keyboard(
            db_user.language,
            resume_callback='locaddon_menu',
            amount_kopeks=missing,
            resume_text=locaddon_text(texts, 'FORK_LOCADDON_BACK_TO_ADDON_BUTTON'),
        ),
    )
    await callback.answer()


async def execute_purchase(callback: types.CallbackQuery, db_user: User, db: AsyncSession) -> None:
    if not await _guard(callback, db_user):
        return
    texts = get_texts(db_user.language)
    subscription = _subscription(db_user)
    if subscription is None:
        await callback.answer(locaddon_text(texts, 'FORK_LOCADDON_NOT_ELIGIBLE'), show_alert=True)
        return
    outcome = await loc_addon.purchase(db, db_user, subscription)
    if outcome.result == loc_addon.BuyResult.INSUFFICIENT_FUNDS:
        await _insufficient(
            callback, db_user, outcome.missing_kopeks, subscription_id=subscription.id, mode=locaddon_cart.CART_MODE_BUY
        )
        return
    if outcome.result == loc_addon.BuyResult.NOT_ACTIVE:
        await callback.answer(locaddon_text(texts, 'FORK_LOCADDON_NOT_ELIGIBLE'), show_alert=True)
        return
    if outcome.result == loc_addon.BuyResult.UNAVAILABLE:
        await callback.answer(locaddon_text(texts, 'FORK_LOCADDON_UNAVAILABLE'), show_alert=True)
        return
    addon = outcome.addon
    if outcome.result == loc_addon.BuyResult.OK:
        await locaddon_cart.clear_cart(db_user.id, subscription.id)
        done = locaddon_text(
            texts,
            'FORK_LOCADDON_BOUGHT',
            gb=loc_addon.traffic_gb(),
            end_date=format_local_datetime(addon.end_date, '%d.%m.%Y'),
        )
        await _notify_admins(
            callback,
            db_user,
            f'💎 <b>Премиум-локация куплена</b>\n{_who(db_user)}, {settings.format_price(loc_addon.price_kopeks())}',
        )
    else:
        done = None
    text, keyboard = build_screen(texts, subscription, addon)
    await safe_edit_or_resend(callback.message, f'{done}\n\n{text}' if done else text, reply_markup=keyboard)
    await callback.answer()


def subscription_line(texts, addon) -> str | None:
    """Строка об опции для экрана «Подписка»: пока опция идёт или на паузе."""
    if loc_addon.is_paused(addon):
        return locaddon_text(
            texts,
            'FORK_LOCADDON_SUB_LINE_PAUSED',
            days=days_text(texts, int(addon.paused_remaining_seconds or 0)),
            left=format_gb(texts, loc_addon.remaining_bytes(addon)),
        )
    if not loc_addon.is_running(addon):
        return None
    end_date = format_local_datetime(addon.end_date, '%d.%m.%Y')
    if addon.status == loc_addon.STATUS_LIMITED:
        return locaddon_text(texts, 'FORK_LOCADDON_SUB_LINE_LIMITED', end_date=end_date)
    return locaddon_text(
        texts,
        'FORK_LOCADDON_SUB_LINE',
        used=format_gb(texts, int(addon.used_bytes or 0)),
        limit=format_gb(texts, loc_addon.limit_bytes(addon)),
        end_date=end_date,
    )


async def show_topup_confirm(callback: types.CallbackQuery, db_user: User, db: AsyncSession) -> None:
    if not await _guard(callback, db_user):
        return
    texts = get_texts(db_user.language)
    subscription = _subscription(db_user)
    addon = await loc_addon.get_addon(db, subscription.id) if subscription is not None else None
    paused = loc_addon.is_paused(addon)
    if not (paused or loc_addon.is_running(addon)):
        await callback.answer(locaddon_text(texts, 'FORK_LOCADDON_NOT_ELIGIBLE'), show_alert=True)
        return
    price = settings.format_price(loc_addon.topup_price_kopeks())
    if paused:
        text = locaddon_text(texts, 'FORK_LOCADDON_TOPUP_CONFIRM_PAUSED', gb=loc_addon.topup_gb(), price=price)
    else:
        text = locaddon_text(
            texts,
            'FORK_LOCADDON_TOPUP_CONFIRM',
            gb=loc_addon.topup_gb(),
            price=price,
            end_date=format_local_datetime(addon.end_date, '%d.%m.%Y'),
        )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=locaddon_text(texts, 'FORK_LOCADDON_PAY_BUTTON', price=price),
                    callback_data='locaddon_topup',
                    style='success',
                )
            ],
            [InlineKeyboardButton(text=texts.BACK, callback_data='locaddon_menu')],
        ]
    )
    await safe_edit_or_resend(callback.message, text, reply_markup=keyboard)
    await callback.answer()


async def execute_topup(callback: types.CallbackQuery, db_user: User, db: AsyncSession) -> None:
    if not await _guard(callback, db_user):
        return
    texts = get_texts(db_user.language)
    subscription = _subscription(db_user)
    if subscription is None:
        await callback.answer(locaddon_text(texts, 'FORK_LOCADDON_NOT_ELIGIBLE'), show_alert=True)
        return
    outcome = await loc_addon.buy_topup(db, db_user, subscription)
    if outcome.result == loc_addon.BuyResult.INSUFFICIENT_FUNDS:
        await _insufficient(
            callback,
            db_user,
            outcome.missing_kopeks,
            subscription_id=subscription.id,
            mode=locaddon_cart.CART_MODE_TOPUP,
        )
        return
    if outcome.result != loc_addon.BuyResult.OK:
        await callback.answer(locaddon_text(texts, 'FORK_LOCADDON_UNAVAILABLE'), show_alert=True)
        return
    addon = outcome.addon
    await locaddon_cart.clear_cart(db_user.id, subscription.id)
    await _notify_admins(
        callback,
        db_user,
        f'💎 <b>Премиум-локация: +{loc_addon.topup_gb()} ГБ</b>\n{_who(db_user)}, {settings.format_price(loc_addon.topup_price_kopeks())}',
    )
    done = locaddon_text(
        texts,
        'FORK_LOCADDON_TOPUP_DONE',
        gb=loc_addon.topup_gb(),
        left=format_gb(texts, loc_addon.remaining_bytes(addon)),
    )
    text, keyboard = build_screen(texts, subscription, addon)
    await safe_edit_or_resend(callback.message, f'{done}\n\n{text}', reply_markup=keyboard)
    await callback.answer()


async def toggle_autopay(callback: types.CallbackQuery, db_user: User, db: AsyncSession) -> None:
    if not await _guard(callback, db_user):
        return
    texts = get_texts(db_user.language)
    subscription = _subscription(db_user)
    addon = (
        await loc_addon.set_autopay(db, subscription.id, callback.data == 'locaddon_autopay_on')
        if subscription
        else None
    )
    text, keyboard = build_screen(texts, subscription, addon)
    await safe_edit_or_resend(callback.message, text, reply_markup=keyboard)
    await callback.answer()


def register_handlers(dp: Dispatcher) -> None:
    dp.callback_query.register(show_menu, F.data == 'locaddon_menu')
    dp.callback_query.register(show_details, F.data == 'locaddon_details')
    dp.callback_query.register(show_confirm, F.data == 'locaddon_buy')
    dp.callback_query.register(execute_purchase, F.data == 'locaddon_buy_confirm')
    dp.callback_query.register(show_topup_confirm, F.data == 'locaddon_topup_ask')
    dp.callback_query.register(execute_topup, F.data == 'locaddon_topup')
    dp.callback_query.register(toggle_autopay, F.data.in_({'locaddon_autopay_on', 'locaddon_autopay_off'}))
