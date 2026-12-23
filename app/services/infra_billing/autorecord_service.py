import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

import structlog
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup

from app.config import settings
from app.external.remnawave_api import InfraBillingNode, RemnaWaveAPI, RemnaWaveAPIError
from app.services.admin_notification_service import AdminNotificationService, NotificationCategory
from app.services.infra_billing import messages
from app.services.infra_billing.money import billing_months, is_payment_shift, paid_on_for
from app.services.infra_billing.store import InfraBillingStore, PriceRow, RecordRow, SqlInfraBillingStore
from app.services.remnawave_service import remnawave_service
from app.utils.cbr_rates import CbrRateUnavailable, get_cbr_usd_rate


logger = structlog.get_logger(__name__)

Notifier = Callable[[str, InlineKeyboardMarkup | None], Awaitable[None]]
ApiFactory = Callable[[], AbstractAsyncContextManager[RemnaWaveAPI]]
RateProvider = Callable[[date], Awaitable[Decimal]]
Outcome = Literal['recorded', 'pending', 'deferred', 'noop', 'failed']

_CENT = Decimal('0.01')
_CURRENCIES = ('RUB', 'USD')
_WARN_AFTER_SECONDS = 3600
_MIN_INTERVAL_SECONDS = 30


def billed_at_for(paid_on: date) -> datetime:
    return datetime.combine(paid_on, time(9, tzinfo=UTC))


def _to_rub(amount: Decimal, fx_rate: Decimal | None) -> Decimal:
    return (amount * (fx_rate or 1)).quantize(_CENT, rounding=ROUND_HALF_UP)


async def _delete_history(api: RemnaWaveAPI, history_uuid: str) -> None:
    """DELETE записи истории; 404 = уже удалена (руками или прошлым DELETE с потерянным ответом)."""
    try:
        await api.delete_infra_billing_history(history_uuid)
    except RemnaWaveAPIError as error:
        if error.status_code != 404:
            raise
        logger.info('Автоучёт оплат: запись истории уже удалена', history_uuid=history_uuid)


def _checked_currency(currency: str) -> str:
    normalized = currency.upper()
    if normalized not in _CURRENCIES:
        raise ValueError(f'неизвестная валюта {currency}')
    return normalized


def _parse_history_amount(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _parse_history_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def matching_history(records: list[dict], provider_uuid: str, amount_rub: Decimal, billed_at: datetime) -> list[dict]:
    """Записи истории панели с тем же провайдером, суммой и датой платежа."""
    amount = amount_rub.quantize(_CENT, rounding=ROUND_HALF_UP)
    return [
        record
        for record in records
        if record.get('providerUuid') == provider_uuid
        and _parse_history_amount(record.get('amount')) == amount
        and _parse_history_time(record.get('billedAt')) == billed_at
    ]


async def _log_only_notifier(text: str, keyboard: InlineKeyboardMarkup | None) -> None:
    logger.warning('Автоучёт оплат: бот не подключён, сообщение не отправлено', text=text)


def _admin_chat_notifier(bot: Bot) -> Notifier:
    async def notify(text: str, keyboard: InlineKeyboardMarkup | None) -> None:
        sent = await AdminNotificationService(bot).send_admin_notification(
            text, keyboard, category=NotificationCategory.INFRASTRUCTURE
        )
        if not sent:
            logger.warning('Автоучёт оплат: сообщение в админ-чат не ушло', text=text)

    return notify


class InfraBillingAutorecordService:
    """Перенос nextBillingAt в Infra billing панели вперёд = оплата: пишет её в историю платежей."""

    def __init__(
        self,
        store: InfraBillingStore,
        api_factory: ApiFactory,
        notifier: Notifier,
        rate_provider: RateProvider = get_cbr_usd_rate,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        panel_configured: Callable[[], bool] = lambda: True,
    ) -> None:
        self.bot: Bot | None = None
        self._store = store
        self._api_factory = api_factory
        self._notifier = notifier
        self._rate_provider = rate_provider
        self._clock = clock
        self._panel_configured = panel_configured
        self._lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._restart_tasks: set[asyncio.Task] = set()
        # Отложенная оплата ноды (нет курса ЦБ, неизвестная валюта): когда впервые заметили и о чём уже предупредили
        self._deferred_since: dict[str, datetime] = {}
        self._fx_warned: set[str] = set()
        self._currency_warned: set[str] = set()
        # Запись 'posting' не уходит в панель: с какого момента и слали ли предупреждение
        self._posting_failed_since: dict[int, datetime] = {}
        self._posting_warned: set[int] = set()
        # Ошибки, уже залогированные как error: повторы того же сбоя каждый тик — warning
        self._logged_errors: set[tuple] = set()

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def set_bot(self, bot: Bot) -> None:
        self.bot = bot
        self._notifier = _admin_chat_notifier(bot)

    async def start(self) -> None:
        # Под lock: параллельные start() (настройки из админки + main.py) не плодят циклы
        async with self._lifecycle_lock:
            await self._stop()

            if not settings.INFRA_BILLING_AUTORECORD_ENABLED:
                logger.info('Автоучёт оплат серверов отключён настройками')
                return
            if not self._panel_configured():
                logger.warning('Автоучёт оплат серверов не запущен: панель RemnaWave не настроена')
                return

            self._task = asyncio.create_task(self._loop())
            logger.info('💳 Сервис автоучёта оплат серверов запущен')

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._stop()

    def schedule_restart(self) -> asyncio.Task | None:
        """Флаг или интервал поменяли в админке: перезапуск (или остановка) в фоне."""
        if self.bot is None:
            # Ещё не подключён в main.py (initialize() применяет настройки из БД раньше) — запустит main.py
            return None
        try:
            task = asyncio.get_running_loop().create_task(self.start())
        except RuntimeError:
            logger.warning('Автоучёт оплат: нет event loop, перезапуск по настройкам пропущен')
            return None
        self._restart_tasks.add(task)
        task.add_done_callback(self._on_restart_done)
        return task

    def _on_restart_done(self, task: asyncio.Task) -> None:
        self._restart_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error('Автоучёт оплат: не удалось перезапустить по настройкам', error=task.exception())

    async def _stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _loop(self) -> None:
        try:
            while True:
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self._log_failure(
                        ('loop', type(error).__name__, str(error)), 'Ошибка автоучёта оплат серверов', error
                    )
                else:
                    self._forget_failures('loop')
                await asyncio.sleep(max(_MIN_INTERVAL_SECONDS, settings.INFRA_BILLING_AUTORECORD_INTERVAL_SECONDS))
        except asyncio.CancelledError:
            logger.info('Сервис автоучёта оплат серверов остановлен')
            raise

    async def tick(self) -> None:
        async with self._lock, self._api_factory() as api:
            try:
                await self._reconcile_posting(api)
            except Exception as error:
                logger.error('Автоучёт оплат: ошибка сверки незаписанных оплат', error=error)
            for node in await api.get_infra_billing_nodes():
                try:
                    await self._process(api, node)
                except Exception as error:
                    logger.error('Автоучёт оплат: ошибка обработки ноды', billing_node=node.uuid, error=error)

    async def process_node(self, billing_node_uuid: str, paid_next_billing_at: datetime | None = None) -> Outcome:
        """paid_next_billing_at — дата после «Оплатил»: оплату за неё мог уже записать тик."""
        async with self._lock, self._api_factory() as api:
            node = next((n for n in await api.get_infra_billing_nodes() if n.uuid == billing_node_uuid), None)
            if node is None:
                logger.warning('Автоучёт оплат: биллинг-нода не найдена в панели', billing_node=billing_node_uuid)
                return 'noop'
            outcome = await self._process(api, node)
            if (
                outcome == 'noop'
                and paid_next_billing_at is not None
                and await self._store.has_active_record(billing_node_uuid, paid_next_billing_at)
            ):
                return 'recorded'
            return outcome

    async def ensure_tracked(self, node: InfraBillingNode) -> None:
        """Запомнить дату ноды, если поллер её ещё не видел: иначе следующий сдвиг — «первая встреча» без оплаты."""
        if await self._store.get_price(node.uuid) is None:
            await self._store.upsert_seen(node.uuid, node.label, node.next_billing_at)
            logger.info('Автоучёт оплат: биллинг-нода взята на учёт', billing_node=node.uuid)

    async def get_record(self, record_id: int) -> RecordRow | None:
        return await self._store.get_record(record_id)

    async def get_price(self, billing_node_uuid: str) -> PriceRow | None:
        return await self._store.get_price(billing_node_uuid)

    async def reconcile_posting(self) -> None:
        async with self._lock, self._api_factory() as api:
            await self._reconcile_posting(api)

    async def cancel(self, record_id: int) -> str:
        async with self._lock, self._api_factory() as api:
            record = await self._store.get_record(record_id)
            if record is None or record.status != 'recorded':
                return messages.INACTIVE_TEXT
            if record.history_uuid:
                await _delete_history(api, record.history_uuid)
            await self._store.update_record(record.id, status='cancelled')
            logger.info('Автоучёт оплат: запись отменена', record_id=record.id, history_uuid=record.history_uuid)
            return messages.CANCELLED_TEXT if record.history_uuid else messages.NOT_IN_PANEL_TEXT

    async def correct(self, record_id: int, amount: Decimal, currency: str) -> tuple[str, int | None]:
        """amount — итог за этот платёж; цена ноды становится amount / months. Возвращает текст и id новой записи."""
        currency = _checked_currency(currency)
        async with self._lock, self._api_factory() as api:
            old = await self._store.get_record(record_id)
            if old is None or old.status != 'recorded':
                return messages.INACTIVE_TEXT, None
            try:
                fx_rate = await self._rate_for(currency, old.paid_on)
            except CbrRateUnavailable:
                return messages.fx_retry_text(old.paid_on), None
            amount_rub = _to_rub(amount, fx_rate)
            price = (amount / old.months).quantize(_CENT, rounding=ROUND_HALF_UP)

            if old.history_uuid:
                await _delete_history(api, old.history_uuid)
            # Сначала гасим старую запись: уникальность активной записи на ту же дату
            await self._store.update_record(old.id, status='corrected')
            new_id = await self._store.add_record(
                status='posting',
                billing_node_uuid=old.billing_node_uuid,
                provider_uuid=old.provider_uuid,
                label=old.label,
                months=old.months,
                paid_on=old.paid_on,
                old_next_billing_at=old.old_next_billing_at,
                new_next_billing_at=old.new_next_billing_at,
                source_amount=amount,
                source_currency=currency,
                fx_rate=fx_rate,
                amount_rub=amount_rub,
            )
            await self._store.set_price(old.billing_node_uuid, price, currency)
            logger.info('Автоучёт оплат: сумма исправлена', old_record_id=old.id, record_id=new_id)

            new = await self._store.get_record(new_id)
            if not await self._complete_posting(api, new, notify=False):
                return messages.posting_stuck_text(old.label), new_id
            text = messages.corrected_text(amount_rub, old.label, price, currency)
            return (text if old.history_uuid else f'{text}\n{messages.OLD_NOT_IN_PANEL_TEXT}'), new_id

    async def set_price_and_record(self, record_id: int, amount: Decimal, currency: str) -> str:
        """amount — цена за месяц: сохраняется как цена ноды, платёж пишется на paid_on записи."""
        currency = _checked_currency(currency)
        async with self._lock, self._api_factory() as api:
            record = await self._store.get_record(record_id)
            if record is None or record.status != 'pending':
                return messages.INACTIVE_TEXT
            await self._store.set_price(record.billing_node_uuid, amount, currency)
            try:
                fx_rate = await self._rate_for(currency, record.paid_on)
            except CbrRateUnavailable:
                return messages.fx_retry_text(record.paid_on)

            await self._store.update_record(
                record.id,
                status='posting',
                source_amount=amount * record.months,
                source_currency=currency,
                fx_rate=fx_rate,
                amount_rub=_to_rub(amount * record.months, fx_rate),
            )
            record = await self._store.get_record(record.id)
            if not await self._complete_posting(api, record, notify=False):
                return messages.posting_stuck_text(record.label)
            provider_name = await self._provider_name(api, record.billing_node_uuid)
            return messages.recorded_text(record, record.new_next_billing_at, provider_name)

    async def _process(self, api: RemnaWaveAPI, node: InfraBillingNode) -> Outcome:
        row = await self._store.get_price(node.uuid)
        if row is None:
            await self._store.upsert_seen(node.uuid, node.label, node.next_billing_at)
            return 'noop'

        old, new = row.last_seen_next_billing_at, node.next_billing_at
        if not is_payment_shift(old, new):
            self._forget_deferral(node.uuid)
            if new != old or row.label != node.label:
                await self._store.upsert_seen(node.uuid, node.label, new)
            return 'noop'

        if await self._store.has_active_record(node.uuid, new):
            self._forget_deferral(node.uuid)
            await self._store.upsert_seen(node.uuid, node.label, new)
            return 'noop'

        months = billing_months(old, new)
        # Отложенная оплата сохраняет день, когда её впервые заметили
        noticed_at = self._deferred_since.get(node.uuid) or self._clock()
        paid_on = paid_on_for(noticed_at)
        base = {
            'billing_node_uuid': node.uuid,
            'provider_uuid': node.provider_uuid,
            'label': node.label,
            'months': months,
            'paid_on': paid_on,
            'old_next_billing_at': old,
            'new_next_billing_at': new,
        }

        if row.amount is None or row.currency is None:
            self._forget_deferral(node.uuid)
            record_id = await self._store.add_record(status='pending', **base)
            await self._store.upsert_seen(node.uuid, node.label, new)
            logger.info('Автоучёт оплат: оплата без цены ноды', billing_node=node.uuid, record_id=record_id)
            await self._notify(
                messages.no_price_text(node.label, new, node.provider_name), messages.no_price_keyboard(record_id)
            )
            return 'pending'

        currency = row.currency.upper()
        if currency not in _CURRENCIES:
            await self._on_unknown_currency(node, row.currency, noticed_at)
            return 'deferred'
        try:
            fx_rate = await self._rate_for(currency, paid_on)
        except CbrRateUnavailable as error:
            await self._on_fx_unavailable(node, error, noticed_at)
            return 'deferred'
        self._forget_deferral(node.uuid)

        source_amount = row.amount * months
        amount_rub = _to_rub(source_amount, fx_rate)
        # Дату запоминаем до POST: при сбое запись остаётся 'posting' и дубля не будет
        record_id = await self._store.add_record(
            status='posting',
            source_amount=source_amount,
            source_currency=currency,
            fx_rate=fx_rate,
            amount_rub=amount_rub,
            **base,
        )
        await self._store.upsert_seen(node.uuid, node.label, new)

        record = await self._store.get_record(record_id)
        return 'recorded' if await self._complete_posting(api, record, node.provider_name) else 'failed'

    async def _rate_for(self, currency: str, paid_on: date) -> Decimal | None:
        return await self._rate_provider(paid_on) if currency == 'USD' else None

    def _forget_deferral(self, uuid: str) -> None:
        self._deferred_since.pop(uuid, None)
        self._fx_warned.discard(uuid)
        self._currency_warned.discard(uuid)

    async def _on_fx_unavailable(self, node: InfraBillingNode, error: CbrRateUnavailable, noticed_at: datetime) -> None:
        first_noticed = self._deferred_since.setdefault(node.uuid, noticed_at)
        logger.warning('Автоучёт оплат: нет курса ЦБ, запись отложена', billing_node=node.uuid, error=str(error))
        elapsed = (self._clock() - first_noticed).total_seconds()
        if elapsed > _WARN_AFTER_SECONDS and node.uuid not in self._fx_warned:
            self._fx_warned.add(node.uuid)
            await self._notify(messages.fx_delayed_text(node.label), None)

    async def _on_unknown_currency(self, node: InfraBillingNode, currency: str, noticed_at: datetime) -> None:
        self._deferred_since.setdefault(node.uuid, noticed_at)
        logger.error('Автоучёт оплат: неизвестная валюта цены', billing_node=node.uuid, currency=currency)
        if node.uuid not in self._currency_warned:
            self._currency_warned.add(node.uuid)
            await self._notify(messages.unknown_currency_text(currency, node.label), None)

    async def _reconcile_posting(self, api: RemnaWaveAPI) -> None:
        """Записи 'posting' после сбоя POST или рестарта: найти в истории панели или записать заново."""
        for record in await self._store.list_records('posting'):
            try:
                found, history_uuid = await self._find_posted(api, record)
            except Exception as error:
                self._log_failure(
                    ('find', record.id),
                    'Автоучёт оплат: не удалось сверить запись с историей',
                    error,
                    record_id=record.id,
                )
                await self._on_posting_failed(record)
                continue
            provider_name = await self._provider_name(api, record.billing_node_uuid)
            if found:
                logger.info('Автоучёт оплат: оплата найдена в истории панели', record_id=record.id)
                await self._mark_recorded(record, history_uuid, provider_name, notify=True)
            else:
                await self._complete_posting(api, record, provider_name)

    async def _find_posted(self, api: RemnaWaveAPI, record: RecordRow) -> tuple[bool, str | None]:
        """Есть ли в истории запись этой оплаты, не занятая другими записями журнала."""
        billed_at = billed_at_for(record.paid_on)
        matches = matching_history(
            await api.get_infra_billing_history(), record.provider_uuid, record.amount_rub, billed_at
        )
        recorded = await self._store.list_records('recorded')
        claimed = {r.history_uuid for r in recorded if r.history_uuid}
        free = [m.get('uuid') for m in matches if m.get('uuid') not in claimed]
        # Записанные без uuid тоже занимают по одной такой записи истории
        unidentified = sum(
            1
            for r in recorded
            if r.history_uuid is None
            and r.provider_uuid == record.provider_uuid
            and r.amount_rub == record.amount_rub
            and r.paid_on == record.paid_on
        )
        if len(free) <= unidentified:
            return False, None
        return True, free[0] if len(free) == 1 else None

    async def _provider_name(self, api: RemnaWaveAPI, billing_node_uuid: str) -> str:
        try:
            nodes = await api.get_infra_billing_nodes()
        except Exception as error:
            logger.warning('Автоучёт оплат: не удалось получить биллинг-ноды', error=error)
            return ''
        return next((n.provider_name for n in nodes if n.uuid == billing_node_uuid), '')

    async def _post_history(
        self, api: RemnaWaveAPI, provider_uuid: str, amount_rub: Decimal, paid_on: date
    ) -> str | None:
        """POST в историю панели; uuid новой записи, если её удалось однозначно опознать."""
        billed_at = billed_at_for(paid_on)
        before = {record.get('uuid') for record in await api.get_infra_billing_history()}
        after = await api.create_infra_billing_history(provider_uuid, float(amount_rub), billed_at)
        created = [
            record
            for record in matching_history(after, provider_uuid, amount_rub, billed_at)
            if record.get('uuid') not in before
        ]
        if len(created) != 1:
            logger.warning(
                'Автоучёт оплат: не удалось опознать созданную запись истории',
                provider_uuid=provider_uuid,
                amount=str(amount_rub),
                candidates=len(created),
            )
            return None
        return created[0].get('uuid')

    async def _complete_posting(
        self, api: RemnaWaveAPI, record: RecordRow, provider_name: str = '', notify: bool = True
    ) -> bool:
        """Доводит запись 'posting' до 'recorded': POST в панель и (по умолчанию) сообщение в топик."""
        try:
            history_uuid = await self._post_history(api, record.provider_uuid, record.amount_rub, record.paid_on)
        except Exception as error:
            self._log_failure(
                ('posting', record.id),
                'Автоучёт оплат: не удалось записать оплату в панель',
                error,
                exc_info=True,
                record_id=record.id,
            )
            await self._on_posting_failed(record)
            return False
        await self._mark_recorded(record, history_uuid, provider_name, notify)
        return True

    async def _mark_recorded(
        self, record: RecordRow, history_uuid: str | None, provider_name: str, notify: bool
    ) -> None:
        await self._store.update_record(record.id, status='recorded', history_uuid=history_uuid)
        self._posting_failed_since.pop(record.id, None)
        self._posting_warned.discard(record.id)
        self._logged_errors.discard(('find', record.id))
        self._logged_errors.discard(('posting', record.id))
        logger.info('Автоучёт оплат: оплата записана', record_id=record.id, history_uuid=history_uuid)
        if notify:
            await self._notify(
                messages.recorded_text(record, record.new_next_billing_at, provider_name),
                messages.recorded_keyboard(record.id),
            )

    async def _on_posting_failed(self, record: RecordRow) -> None:
        now = self._clock()
        first_failure = self._posting_failed_since.setdefault(record.id, now)
        if (now - first_failure).total_seconds() > _WARN_AFTER_SECONDS and record.id not in self._posting_warned:
            self._posting_warned.add(record.id)
            await self._notify(messages.posting_stuck_text(record.label), None)

    def _log_failure(self, key: tuple, event: str, error: Exception, *, exc_info: bool = False, **fields: Any) -> None:
        """Первый сбой — error (уходит в админ-чат), тот же сбой на следующих тиках — warning."""
        if key in self._logged_errors:
            logger.warning(event, error=str(error), repeated=True, **fields)
            return
        self._logged_errors.add(key)
        logger.error(event, error=error, exc_info=exc_info, **fields)

    def _forget_failures(self, kind: str) -> None:
        self._logged_errors = {key for key in self._logged_errors if key[0] != kind}

    async def _notify(self, text: str, keyboard: InlineKeyboardMarkup | None) -> None:
        try:
            await self._notifier(text, keyboard)
        except Exception as error:
            logger.error('Автоучёт оплат: не удалось отправить сообщение', error=error)


infra_billing_autorecord_service = InfraBillingAutorecordService(
    store=SqlInfraBillingStore(),
    api_factory=remnawave_service.get_api_client,
    notifier=_log_only_notifier,
    panel_configured=lambda: remnawave_service.is_configured,
)
