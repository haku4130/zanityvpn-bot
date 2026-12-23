"""Фоновый учёт опции «Премиум-локация».

Раз в ``LOCATION_ADDON_CHECK_INTERVAL_SECONDS``:
- берёт у панели трафик ноды опции по пользователям за период опции;
- на ``WARN_PERCENT`` предупреждает, на 100 % снимает сквад (локация пропадает, остальные работают);
- по окончании срока продлевает с баланса (автопродление) или выключает опцию;
- за сутки до конца напоминает, если продлить не получится;
- при неактивной подписке ставит опцию на паузу, после продления снимает (страховка к продлению).
"""

import asyncio
import html
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.crud.user import subtract_user_balance
from app.database.database import AsyncSessionLocal
from app.database.models import LocationAddon, Subscription, TransactionType, User
from app.localization.texts import get_texts
from app.services.location_addon import service as loc_addon
from app.services.location_addon.texts import _plain, days_text, locaddon_text
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)

_REMIND_BEFORE = timedelta(days=1)


@dataclass
class _Notice:
    telegram_id: int
    user_id: int
    language: str
    key: str
    values: dict = field(default_factory=dict)
    with_button: bool = True
    button_key: str = 'FORK_LOCADDON_OPEN_BUTTON'
    button_callback: str = 'locaddon_menu'


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _gb_text(texts, value_bytes: int) -> str:
    gb = round(value_bytes / loc_addon.GB, 1)
    unit = texts.get('FORK_GB', '{n} ГБ')
    return unit.replace('{n}', f'{gb:g}') if '{n}' in unit else f'{gb:g} ГБ'


class LocationAddonUsageService:
    def __init__(
        self,
        session_factory=AsyncSessionLocal,
        usage_fetcher=loc_addon.fetch_node_usage,
        panel_sync=loc_addon.sync_panel,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.bot: Bot | None = None
        self._session_factory = session_factory
        self._usage_fetcher = usage_fetcher
        self._panel_sync = panel_sync
        self._clock = clock
        self._lifecycle_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._restart_tasks: set[asyncio.Task] = set()

    def set_bot(self, bot: Bot) -> None:
        self.bot = bot

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        async with self._lifecycle_lock:
            await self._stop()
            if not settings.LOCATION_ADDON_ENABLED:
                logger.info('Учёт премиум-локации отключён настройками')
                return
            self._task = asyncio.create_task(self._loop())
            logger.info('💎 Учёт премиум-локации запущен')

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._stop()

    def schedule_restart(self) -> asyncio.Task | None:
        if self.bot is None:
            return None
        try:
            task = asyncio.get_running_loop().create_task(self.start())
        except RuntimeError:
            return None
        self._restart_tasks.add(task)
        task.add_done_callback(self._restart_tasks.discard)
        return task

    async def _stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # warning, не error: error уходит в админ-чат и повторялся бы каждые 10 минут
                logger.warning('Ошибка учёта премиум-локации', error=error)
            await asyncio.sleep(max(60, int(settings.LOCATION_ADDON_CHECK_INTERVAL_SECONDS)))

    async def tick(self) -> dict[str, int]:
        stats = {
            'checked': 0,
            'warned': 0,
            'limited': 0,
            'renewed': 0,
            'expired': 0,
            'reminded': 0,
            'paused': 0,
            'resumed': 0,
        }
        if not loc_addon.is_configured():
            return stats
        now = self._clock()

        async with self._session_factory() as db:
            rows = (
                await db.execute(
                    select(LocationAddon.id, LocationAddon.period_start, LocationAddon.status).where(
                        LocationAddon.status.in_(
                            (loc_addon.STATUS_ACTIVE, loc_addon.STATUS_LIMITED, loc_addon.STATUS_PAUSED)
                        )
                    )
                )
            ).all()
        if not rows:
            return stats

        usage_by_start: dict[date, dict[int, int] | None] = {}
        running_starts = {_utc(row.period_start).date() for row in rows if row.status != loc_addon.STATUS_PAUSED}
        for start_day in running_starts:
            try:
                usage_by_start[start_day] = await self._usage_fetcher(start_day, now.date())
            except Exception as error:
                logger.warning('Премиум-локация: панель не отдала трафик ноды опции', start=str(start_day), error=error)
                usage_by_start[start_day] = None

        notices: list[_Notice] = []
        for row in rows:
            start_day = _utc(row.period_start).date()
            try:
                outcome = await self._process(row.id, start_day, usage_by_start.get(start_day), now, notices)
            except Exception as error:
                logger.warning('Премиум-локация: не удалось обработать опцию', addon_id=row.id, error=error)
                continue
            stats['checked'] += 1
            if outcome:
                stats[outcome] += 1

        for notice in notices:
            await self._send(notice)
        return stats

    async def _process(
        self, addon_id: int, usage_day: date, usage: dict[int, int] | None, now: datetime, notices: list[_Notice]
    ) -> str | None:
        async with self._session_factory() as db:
            subscription_id = (
                await db.execute(select(LocationAddon.subscription_id).where(LocationAddon.id == addon_id))
            ).scalar_one_or_none()
            if subscription_id is None:
                return None
            # Сначала подписка, потом опция: в том же порядке блокирует продление подписки
            subscription = (
                await db.execute(
                    select(Subscription)
                    .where(Subscription.id == subscription_id)
                    .options(selectinload(Subscription.user))
                    .with_for_update(of=Subscription)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            addon = (
                await db.execute(
                    select(LocationAddon)
                    .where(LocationAddon.id == addon_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if addon is None or addon.subscription_id != subscription_id:
                return None
            if addon.status not in (loc_addon.STATUS_ACTIVE, loc_addon.STATUS_LIMITED, loc_addon.STATUS_PAUSED):
                return None
            # Окно учёта сдвинули после снимка (продление сняло паузу): трафик старого окна не годится
            if _utc(addon.period_start).date() != usage_day:
                usage = None
            user: User = subscription.user
            outcome: str | None = None
            texts = get_texts(user.language)
            eligible = loc_addon.subscription_eligible(subscription, now)
            squads_before = list(subscription.addon_squads or [])
            # Паузу сняли вне тика (продление в crud): сквад уже в БД, но в панель мог не уйти
            resumed_outside = bool(addon.resume_notice_pending)

            if loc_addon.is_paused(addon):
                if not eligible:
                    return None
                loc_addon.resume(addon, subscription, now)
                outcome = 'resumed'
            elif not eligible:
                self._update_usage(addon, subscription, user, usage, now)
                if loc_addon.pause(addon, subscription, now):
                    outcome = 'paused'
                    notices.append(
                        self._notice(
                            user,
                            'FORK_LOCADDON_PAUSED',
                            button_key='FORK_LOCADDON_EXTEND_SUB_BUTTON',
                            button_callback='subscription_extend',
                            days=days_text(texts, int(addon.paused_remaining_seconds or 0)),
                            left=_gb_text(texts, loc_addon.remaining_bytes(addon)),
                        )
                    )
                else:
                    outcome = await self._finish_period(db, addon, subscription, user, now, notices)
            elif _utc(addon.end_date) <= now:
                outcome = await self._finish_period(db, addon, subscription, user, now, notices)
            else:
                self._update_usage(addon, subscription, user, usage, now)
                limit = loc_addon.limit_bytes(addon)
                used = int(addon.used_bytes or 0)
                if addon.status == loc_addon.STATUS_ACTIVE and limit and used >= limit:
                    addon.status = loc_addon.STATUS_LIMITED
                    outcome = 'limited'
                    notices.append(
                        self._notice(
                            user,
                            'FORK_LOCADDON_LIMITED',
                            gb=loc_addon.topup_gb(),
                            price=settings.format_price(loc_addon.topup_price_kopeks()),
                        )
                    )
                elif addon.status == loc_addon.STATUS_LIMITED and used < limit:
                    addon.status = loc_addon.STATUS_ACTIVE
                elif (
                    addon.status == loc_addon.STATUS_ACTIVE
                    and not addon.warned_usage
                    and limit
                    and used * 100 >= limit * loc_addon.warn_percent()
                ):
                    addon.warned_usage = True
                    outcome = 'warned'
                    notices.append(
                        self._notice(
                            user, 'FORK_LOCADDON_WARN', used=_gb_text(texts, used), limit=_gb_text(texts, limit)
                        )
                    )

                if outcome is None and not addon.reminded_expiry and _utc(addon.end_date) - now <= _REMIND_BEFORE:
                    hint = self._renewal_hint(texts, addon, subscription, user, _utc(addon.end_date))
                    addon.reminded_expiry = True
                    if hint:
                        outcome = 'reminded'
                        notices.append(
                            self._notice(
                                user,
                                'FORK_LOCADDON_REMIND',
                                end_date=format_local_datetime(addon.end_date, '%d.%m.%Y %H:%M'),
                                hint=hint,
                            )
                        )

            # Паузу могло снять и продление подписки (crud): сообщаем отсюда, один раз
            if addon.status in (loc_addon.STATUS_ACTIVE, loc_addon.STATUS_LIMITED) and addon.resume_notice_pending:
                addon.resume_notice_pending = False
                notices.append(
                    self._notice(
                        user,
                        'FORK_LOCADDON_RESUMED',
                        end_date=format_local_datetime(addon.end_date, '%d.%m.%Y'),
                        left=_gb_text(texts, loc_addon.remaining_bytes(addon)),
                    )
                )

            loc_addon.apply_addon_squads(subscription, addon, now)
            # pause/resume сами меняют сквады, поэтому сравниваем с исходными
            changed = list(subscription.addon_squads or []) != squads_before
            await db.commit()
            if changed or (resumed_outside and not addon.resume_notice_pending):
                await self._panel_sync(db, subscription)
            return outcome

    @staticmethod
    def _update_usage(addon, subscription, user, usage: dict[int, int] | None, now: datetime) -> None:
        if usage is None:
            return
        panel_id = loc_addon.panel_user_id(subscription, user)
        total = usage.get(int(panel_id), 0) if panel_id else 0
        addon.used_bytes = loc_addon.used_total(addon, total - int(addon.baseline_bytes or 0))
        addon.usage_checked_at = now

    def _renewal_hint(self, texts, addon, subscription, user, end: datetime) -> str | None:
        """Текст напоминания, если автопродление не сработает; None — если сработает или будет пауза."""
        if not loc_addon.subscription_eligible(subscription, end):
            return None
        if not addon.autopay:
            return locaddon_text(texts, 'FORK_LOCADDON_REMIND_NO_AUTOPAY')
        missing = loc_addon.price_kopeks() - int(user.balance_kopeks or 0)
        if missing > 0:
            return locaddon_text(texts, 'FORK_LOCADDON_REMIND_TOPUP', missing=settings.format_price(missing))
        return None

    async def _finish_period(self, db, addon, subscription, user, now: datetime, notices: list[_Notice]) -> str:
        price = loc_addon.price_kopeks()
        can_renew = (
            addon.autopay
            and loc_addon.subscription_eligible(subscription, now)
            and int(user.balance_kopeks or 0) >= price
        )
        if can_renew:
            baseline = await loc_addon.baseline_for(loc_addon.panel_user_id(subscription, user), now)
            charged = price == 0 or await subtract_user_balance(
                db,
                user,
                price,
                f'Премиум-локация: продление на {loc_addon.period_days()} дн.',
                create_transaction=True,
                transaction_type=TransactionType.SUBSCRIPTION_PAYMENT,
                commit=False,
            )
            if charged:
                loc_addon.start_period(addon, now=now, baseline=baseline, source=addon.source or 'purchase')
                notices.append(
                    self._notice(
                        user,
                        'FORK_LOCADDON_RENEWED',
                        end_date=format_local_datetime(addon.end_date, '%d.%m.%Y'),
                        price=settings.format_price(price),
                        gb=loc_addon.traffic_gb(),
                    )
                )
                return 'renewed'
        addon.status = loc_addon.STATUS_EXPIRED
        notices.append(self._notice(user, 'FORK_LOCADDON_EXPIRED', with_button=False))
        return 'expired'

    @staticmethod
    def _notice(
        user: User,
        key: str,
        *,
        with_button: bool = True,
        button_key: str = 'FORK_LOCADDON_OPEN_BUTTON',
        button_callback: str = 'locaddon_menu',
        **values,
    ) -> _Notice:
        return _Notice(
            telegram_id=user.telegram_id or 0,
            user_id=user.id,
            language=user.language or 'ru',
            key=key,
            values=values,
            with_button=with_button,
            button_key=button_key,
            button_callback=button_callback,
        )

    async def notify_user(self, user: User, key: str, values: dict, *, bot: Bot | None = None) -> None:
        """Уведомление вне цикла учёта (покупка после пополнения): та же доставка — Telegram или письмо."""
        notice = _Notice(
            telegram_id=user.telegram_id,
            user_id=user.id,
            language=user.language or 'ru',
            key=key,
            values=values,
        )
        await self._send(notice, bot=bot)

    async def _send(self, notice: _Notice, *, bot: Bot | None = None) -> None:
        if not notice.telegram_id:
            await self._send_email(notice)
            return
        bot = bot or self.bot
        if bot is None:
            return
        texts = get_texts(notice.language)
        markup = None
        if notice.with_button:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=locaddon_text(texts, notice.button_key), callback_data=notice.button_callback
                        )
                    ]
                ]
            )
        try:
            await asyncio.wait_for(
                bot.send_message(
                    chat_id=notice.telegram_id,
                    text=locaddon_text(texts, notice.key, **notice.values),
                    reply_markup=markup,
                    parse_mode='HTML',
                ),
                timeout=15,
            )
        except (TelegramForbiddenError, TelegramBadRequest) as error:
            logger.info('Премиум-локация: уведомление не доставлено', telegram_id=notice.telegram_id, error=str(error))
        except Exception as error:
            logger.warning('Премиум-локация: ошибка отправки уведомления', telegram_id=notice.telegram_id, error=error)

    async def _send_email(self, notice: _Notice) -> None:
        """Пользователю без Telegram — письмо (только при подтверждённой почте)."""
        from app.services.notification_delivery_service import notification_delivery_service
        from app.services.notification_types import NotificationType

        title, message = email_parts(locaddon_text(get_texts(notice.language), notice.key, **notice.values))
        try:
            async with self._session_factory() as db:
                user = await db.get(User, notice.user_id)
                if user is None or not user.email:
                    return
                await notification_delivery_service.send_notification(
                    user=user,
                    notification_type=NotificationType.LOCATION_ADDON,
                    context={'title': title, 'message': message},
                    use_websocket=False,
                )
        except Exception as error:
            logger.warning('Премиум-локация: ошибка отправки письма', user_id=notice.user_id, error=error)


_TAG_RE = re.compile(r'<[^<>]+>')
_BOLD_RE = re.compile(r'<b>(.*?)</b>', re.DOTALL)


def email_parts(text: str) -> tuple[str, str]:
    """Телеграм-текст → тема и тело письма: без маркеров эмодзи и HTML-тегов."""
    plain_text = _plain(text)
    bold = _BOLD_RE.search(plain_text)
    title = _TAG_RE.sub('', bold.group(1)).strip(' :.') if bold else ''
    message = html.unescape(_TAG_RE.sub('', plain_text)).strip()
    return html.unescape(title) or 'Премиум-локация', message


location_addon_usage_service = LocationAddonUsageService()
