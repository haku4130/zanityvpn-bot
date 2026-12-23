import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message

from app.external.remnawave_api import InfraBillingNode, RemnaWaveAPIError
from app.services.infra_billing import messages


NOV_24 = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)
DEC_24 = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
FEB_24 = datetime(2027, 2, 24, 1, 0, tzinfo=UTC)
BILLED_NOV_22 = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)

CANCELLED = '↩️ Запись отменена. Дата оплаты в панели не менялась — поправь её там, если нужно.'
INACTIVE = 'Запись уже не активна.'
NOT_IN_PANEL = 'Запись в панели не найдена — удали её вручную в истории платежей.'


def _node(uuid: str = 'b1', next_at: datetime = DEC_24, label: str = 'NODE-1') -> InfraBillingNode:
    return InfraBillingNode(
        uuid=uuid,
        node_uuid='n1',
        provider_uuid='p1',
        provider_name='HostA',
        label=label,
        next_billing_at=next_at,
    )


async def _seed(
    store, amount: str | None, currency: str | None, seen: datetime = NOV_24, uuid: str = 'b1', label: str = 'NODE-1'
) -> None:
    await store.upsert_seen(uuid, label, seen)
    if amount is not None:
        await store.set_price(uuid, Decimal(amount), currency)


async def _recorded(memory_store, make_harness, amount='850', currency='RUB', next_at=DEC_24, **kwargs):
    await _seed(memory_store, amount, currency)
    h = make_harness([_node(next_at=next_at)], **kwargs)
    await h.service.tick()
    (record,) = memory_store.records.values()
    assert record.status == 'recorded'
    return h, record


async def _add_posting(store, uuid: str = 'b1', amount_rub: str = '850.00', label: str = 'NODE-1') -> int:
    return await store.add_record(
        status='posting',
        billing_node_uuid=uuid,
        provider_uuid='p1',
        label=label,
        months=1,
        paid_on=date(2026, 11, 22),
        old_next_billing_at=NOV_24,
        new_next_billing_at=DEC_24,
        source_amount=Decimal(amount_rub),
        source_currency='RUB',
        amount_rub=Decimal(amount_rub),
    )


async def test_cancel_deletes_history_and_marks_cancelled(memory_store, make_harness):
    h, record = await _recorded(memory_store, make_harness)
    history_uuid = record.history_uuid

    reply = await h.service.cancel(record.id)

    assert reply == CANCELLED
    assert h.api.deletes == [history_uuid]
    assert h.api.history == []
    assert memory_store.records[record.id].status == 'cancelled'
    # Дату в панели не трогаем — повторной записи нет
    await h.service.tick()
    assert len(h.api.posts) == 1


async def test_cancel_twice_reports_inactive(memory_store, make_harness):
    h, record = await _recorded(memory_store, make_harness)

    await h.service.cancel(record.id)
    reply = await h.service.cancel(record.id)

    assert reply == INACTIVE
    assert len(h.api.deletes) == 1


async def test_cancel_unknown_record_reports_inactive(memory_store, make_harness):
    h = make_harness([])

    assert await h.service.cancel(999) == INACTIVE


async def test_cancel_without_history_uuid_asks_manual_delete(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node()])
    h.api.post_extra_copies = 1
    await h.service.tick()
    (record,) = memory_store.records.values()
    assert record.history_uuid is None

    reply = await h.service.cancel(record.id)

    assert reply == NOT_IN_PANEL
    assert h.api.deletes == []
    assert memory_store.records[record.id].status == 'cancelled'


async def test_correct_replaces_history_and_updates_price(memory_store, make_harness):
    h, old = await _recorded(memory_store, make_harness)

    reply, new_id = await h.service.correct(old.id, Decimal(900), 'RUB')

    assert new_id == old.id + 1

    assert reply == '✏️ Сумма исправлена: 900 ₽. Новая цена NODE-1: 900 ₽/мес.'
    assert h.api.deletes == [old.history_uuid]
    assert h.api.posts[-1] == ('p1', 900.0, BILLED_NOV_22)
    assert len(h.api.posts) == 2
    assert memory_store.records[old.id].status == 'corrected'
    new = memory_store.records[old.id + 1]
    assert new.status == 'recorded'
    assert new.history_uuid == h.api.history[0]['uuid']
    assert new.history_uuid != old.history_uuid
    assert new.amount_rub == Decimal('900.00')
    assert new.months == 1
    assert new.paid_on == old.paid_on
    assert new.new_next_billing_at == old.new_next_billing_at
    price = await memory_store.get_price('b1')
    assert (price.amount, price.currency) == (Decimal('900.00'), 'RUB')
    # Ответ возвращается хендлеру, отдельного сообщения в топик нет
    assert len(h.messages) == 1


async def test_correct_three_months_sets_monthly_price(memory_store, make_harness):
    h, old = await _recorded(memory_store, make_harness, amount='300', next_at=FEB_24)
    assert old.months == 3

    reply, new_id = await h.service.correct(old.id, Decimal(1050), 'RUB')

    assert new_id == old.id + 1

    assert reply == '✏️ Сумма исправлена: 1 050 ₽. Новая цена NODE-1: 350 ₽/мес.'
    assert h.api.posts[-1][1] == 1050.0
    price = await memory_store.get_price('b1')
    assert (price.amount, price.currency) == (Decimal('350.00'), 'RUB')
    new = memory_store.records[old.id + 1]
    assert new.months == 3
    assert new.amount_rub == Decimal('1050.00')


async def test_correct_usd_uses_rate_of_paid_on_not_today(memory_store, make_harness):
    h, old = await _recorded(memory_store, make_harness, amount='4.25', currency='USD', rate=Decimal('81.2345'))
    h.now = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    h.rate_calls.clear()

    reply, new_id = await h.service.correct(old.id, Decimal(5), 'usd')

    assert new_id == old.id + 1

    assert h.rate_calls == [date(2026, 11, 22)]
    assert h.api.posts[-1] == ('p1', 406.17, BILLED_NOV_22)
    assert reply == '✏️ Сумма исправлена: 406,17 ₽. Новая цена NODE-1: 5.00 $/мес.'
    new = memory_store.records[old.id + 1]
    assert (new.source_amount, new.source_currency, new.fx_rate) == (Decimal('5.00'), 'USD', Decimal('81.2345'))
    price = await memory_store.get_price('b1')
    assert (price.amount, price.currency) == (Decimal('5.00'), 'USD')


async def test_correct_usd_without_rate_changes_nothing(memory_store, make_harness):
    h, old = await _recorded(memory_store, make_harness)
    h.rate_error = True

    reply, new_id = await h.service.correct(old.id, Decimal(5), 'USD')

    assert new_id is None

    assert reply == '⚠️ Нет курса ЦБ на 22.11.2026 — попробуй ещё раз позже.'
    assert h.api.deletes == []
    assert memory_store.records[old.id].status == 'recorded'
    assert len(memory_store.records) == 1


async def test_correct_inactive_record(memory_store, make_harness):
    h, old = await _recorded(memory_store, make_harness)
    await h.service.cancel(old.id)

    assert await h.service.correct(old.id, Decimal(900), 'RUB') == (INACTIVE, None)
    assert len(h.api.posts) == 1


async def test_correct_without_history_uuid_asks_manual_delete_of_old(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node()])
    h.api.post_extra_copies = 1
    await h.service.tick()
    (old,) = memory_store.records.values()
    h.api.post_extra_copies = 0

    reply, new_id = await h.service.correct(old.id, Decimal(900), 'RUB')

    assert new_id == old.id + 1

    assert reply == (
        '✏️ Сумма исправлена: 900 ₽. Новая цена NODE-1: 900 ₽/мес.\n'
        'Старую запись в панели удали вручную в истории платежей.'
    )
    assert h.api.deletes == []
    assert memory_store.records[old.id].status == 'corrected'
    assert memory_store.records[old.id + 1].status == 'recorded'


async def test_correct_post_failure_is_completed_by_next_tick(memory_store, make_harness):
    h, old = await _recorded(memory_store, make_harness)
    h.api.fail_post = True

    reply, new_id = await h.service.correct(old.id, Decimal(900), 'RUB')

    # Запись создана, но ещё posting: кнопки к ней пришлёт тик
    assert new_id == old.id + 1

    assert reply == '⚠️ Не удалось записать оплату <code>NODE-1</code> в панель — повторяю.'
    new = memory_store.records[old.id + 1]
    assert new.status == 'posting'
    assert memory_store.records[old.id].status == 'corrected'

    h.api.fail_post = False
    await h.service.tick()

    assert memory_store.records[new.id].status == 'recorded'
    assert h.api.posts[-1][1] == 900.0
    text, _ = h.messages[-1]
    assert '✅ <b>Оплата учтена</b>' in text
    assert '<b>900 ₽</b>' in text


async def test_set_price_records_pending(memory_store, make_harness):
    await _seed(memory_store, None, None)
    h = make_harness([_node()])
    await h.service.tick()
    (pending,) = memory_store.records.values()
    assert pending.status == 'pending'
    h.now = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)

    reply = await h.service.set_price_and_record(pending.id, Decimal(850), 'RUB')

    assert h.api.posts == [('p1', 850.0, BILLED_NOV_22)]
    record = memory_store.records[pending.id]
    assert record.status == 'recorded'
    assert record.history_uuid == h.api.history[0]['uuid']
    assert record.amount_rub == Decimal('850.00')
    assert (record.source_amount, record.source_currency) == (Decimal(850), 'RUB')
    price = await memory_store.get_price('b1')
    assert (price.amount, price.currency) == (Decimal(850), 'RUB')
    assert reply == messages.recorded_text(record, DEC_24, 'HostA')
    assert '<code>NODE-1</code> (HostA)' in reply
    assert len(h.messages) == 1


async def test_set_price_usd_multiplies_months_and_uses_paid_on_rate(memory_store, make_harness):
    await _seed(memory_store, None, None)
    h = make_harness([_node(next_at=FEB_24)], rate=Decimal(80))
    await h.service.tick()
    (pending,) = memory_store.records.values()
    h.now = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)

    await h.service.set_price_and_record(pending.id, Decimal('4.25'), 'USD')

    assert h.rate_calls == [date(2026, 11, 22)]
    assert h.api.posts == [('p1', 1020.0, BILLED_NOV_22)]
    record = memory_store.records[pending.id]
    assert (record.months, record.fx_rate, record.amount_rub) == (3, Decimal(80), Decimal('1020.00'))


async def test_set_price_without_rate_keeps_pending_but_saves_price(memory_store, make_harness):
    await _seed(memory_store, None, None)
    h = make_harness([_node()], rate_error=True)
    await h.service.tick()
    (pending,) = memory_store.records.values()

    reply = await h.service.set_price_and_record(pending.id, Decimal('4.25'), 'USD')

    assert reply == '⚠️ Нет курса ЦБ на 22.11.2026 — попробуй ещё раз позже.'
    assert h.api.posts == []
    assert memory_store.records[pending.id].status == 'pending'
    price = await memory_store.get_price('b1')
    assert (price.amount, price.currency) == (Decimal('4.25'), 'USD')


async def test_set_price_on_recorded_reports_inactive(memory_store, make_harness):
    h, record = await _recorded(memory_store, make_harness)

    assert await h.service.set_price_and_record(record.id, Decimal(900), 'RUB') == INACTIVE
    assert len(h.api.posts) == 1


async def test_posting_after_restart_is_completed_not_duplicated(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB', seen=DEC_24)
    record_id = await _add_posting(memory_store)
    h = make_harness([_node()])
    h.api.history.append({'uuid': 'h-old', 'providerUuid': 'p1', 'amount': 850, 'billedAt': '2026-11-22T09:00:00.000Z'})

    await h.service.tick()

    assert h.api.posts == []
    record = memory_store.records[record_id]
    assert (record.status, record.history_uuid) == ('recorded', 'h-old')
    assert len(h.messages) == 1
    assert '✅ <b>Оплата учтена</b>' in h.messages[0][0]
    assert '(HostA)' in h.messages[0][0]


async def test_posting_after_restart_without_match_posts_once(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB', seen=DEC_24)
    record_id = await _add_posting(memory_store)
    h = make_harness([_node()])

    await h.service.reconcile_posting()
    await h.service.tick()

    assert h.api.posts == [('p1', 850.0, BILLED_NOV_22)]
    record = memory_store.records[record_id]
    assert (record.status, record.history_uuid) == ('recorded', h.api.history[0]['uuid'])
    assert len(h.messages) == 1


async def test_reconcile_ignores_history_claimed_by_other_record(memory_store, make_harness):
    # Две ноды у одного провайдера по одной цене — запись первой не считается записью второй
    await _seed(memory_store, '350', 'RUB', uuid='b1', label='NODE-1')
    await _seed(memory_store, '350', 'RUB', uuid='b2', label='NODE-2', seen=DEC_24)
    h = make_harness([_node(uuid='b1', label='NODE-1'), _node(uuid='b2', label='NODE-2')])
    await h.service.tick()
    (first,) = memory_store.records.values()
    second_id = await _add_posting(memory_store, uuid='b2', amount_rub='350.00', label='NODE-2')

    await h.service.tick()

    assert [post[1] for post in h.api.posts] == [350.0, 350.0]
    second = memory_store.records[second_id]
    assert second.status == 'recorded'
    assert second.history_uuid not in (None, first.history_uuid)


async def test_stuck_posting_alerts_once_after_hour(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node()])
    h.api.fail_post = True
    start = h.now

    await h.service.tick()
    h.now = start + timedelta(minutes=30)
    await h.service.tick()
    assert h.messages == []
    assert len(h.api.posts) == 2

    h.now = start + timedelta(seconds=3601)
    await h.service.tick()
    assert h.messages == [('⚠️ Не удалось записать оплату <code>NODE-1</code> в панель — повторяю.', None)]

    h.now = start + timedelta(hours=2)
    await h.service.tick()
    assert len(h.messages) == 1

    h.api.fail_post = False
    await h.service.tick()
    (record,) = memory_store.records.values()
    assert record.status == 'recorded'
    assert len(h.api.posts) == 5
    assert len(h.messages) == 2
    assert '✅ <b>Оплата учтена</b>' in h.messages[-1][0]


async def test_cancel_when_history_already_deleted_succeeds(memory_store, make_harness):
    h, record = await _recorded(memory_store, make_harness)
    h.api.history.clear()  # удалили руками в панели или потерялся ответ на прошлый DELETE

    reply = await h.service.cancel(record.id)

    assert reply == CANCELLED
    assert h.api.deletes == [record.history_uuid]
    assert memory_store.records[record.id].status == 'cancelled'


async def test_correct_when_history_already_deleted_succeeds(memory_store, make_harness):
    h, old = await _recorded(memory_store, make_harness)
    h.api.history.clear()

    reply, new_id = await h.service.correct(old.id, Decimal(900), 'RUB')

    assert new_id == old.id + 1

    assert reply == '✏️ Сумма исправлена: 900 ₽. Новая цена NODE-1: 900 ₽/мес.'
    assert memory_store.records[old.id].status == 'corrected'
    assert memory_store.records[old.id + 1].status == 'recorded'
    assert h.api.posts[-1][1] == 900.0


async def test_delete_error_other_than_404_keeps_record(memory_store, make_harness):
    h, record = await _recorded(memory_store, make_harness)
    h.api.fail_delete = True

    with pytest.raises(RemnaWaveAPIError):
        await h.service.cancel(record.id)
    with pytest.raises(RemnaWaveAPIError):
        await h.service.correct(record.id, Decimal(900), 'RUB')

    assert memory_store.records[record.id].status == 'recorded'
    assert len(memory_store.records) == 1
    assert len(h.api.posts) == 1


async def test_correct_usd_multi_month_shows_entered_total(memory_store, make_harness):
    h, old = await _recorded(
        memory_store, make_harness, amount='4.25', currency='USD', next_at=FEB_24, rate=Decimal(80)
    )
    assert old.months == 3

    reply, new_id = await h.service.correct(old.id, Decimal(5), 'USD')

    assert new_id == old.id + 1

    assert reply == '✏️ Сумма исправлена: 400 ₽. Новая цена NODE-1: 1.67 $/мес.'
    new = memory_store.records[old.id + 1]
    assert (new.source_amount, new.amount_rub) == (Decimal(5), Decimal('400.00'))
    text = messages.recorded_text(new, FEB_24)
    assert '<b>400 ₽</b> ($5.00 × 80,00 ₽, ЦБ на 22.11) · 3 мес' in text


async def test_actions_reject_unknown_currency(memory_store, make_harness):
    await _seed(memory_store, None, None)
    h = make_harness([_node()])
    await h.service.tick()
    (pending,) = memory_store.records.values()

    with pytest.raises(ValueError):
        await h.service.set_price_and_record(pending.id, Decimal(10), 'EUR')

    assert (await memory_store.get_price('b1')).amount is None
    assert memory_store.records[pending.id].status == 'pending'


@pytest.mark.parametrize(
    ('kind', 'label', 'currency', 'expected'),
    [
        ('fix', 'NODE-1', 'RUB', '✏️ Новая сумма для NODE-1 · запись #7\nОтветь на это сообщение суммой в рублях: 900'),
        (
            'fix',
            'NODE-1',
            'USD',
            (
                '✏️ Новая сумма для NODE-1 · запись #7\n'
                'Ответь на это сообщение суммой в долларах: 5.49 (или 345 ₽, если в рублях)'
            ),
        ),
        (
            'price',
            'A<B',
            'RUB',
            '💰 Цена за месяц для A&lt;B · запись #7\nОтветь на это сообщение суммой в рублях: 850',
        ),
        (
            'price',
            'A<B',
            'USD',
            (
                '💰 Цена за месяц для A&lt;B · запись #7\n'
                'Ответь на это сообщение суммой в долларах: 4.25 (или 345 ₽, если в рублях)'
            ),
        ),
    ],
)
def test_prompt_texts_name_default_currency(kind, label, currency, expected):
    assert messages.prompt_text(kind, label, 7, currency) == expected


async def _press_paid(h, monkeypatch, node: InfraBillingNode) -> MagicMock:
    """«Оплатил» под напоминанием: настоящий хендлер, сервис из обвязки, фейковое API панели."""
    import app.handlers.admin.infra_billing as handlers
    from app.config import settings

    @asynccontextmanager
    async def get_api_client():
        yield h.api

    monkeypatch.setattr(handlers, 'infra_billing_autorecord_service', h.service)
    monkeypatch.setattr(handlers, 'remnawave_service', SimpleNamespace(get_api_client=get_api_client))
    monkeypatch.setattr(type(settings), 'is_admin', lambda self, telegram_id=None, email=None: True)

    message = MagicMock(spec=Message)
    message.chat = SimpleNamespace(id=-100, type='supergroup')
    message.message_id = 100
    message.reply = AsyncMock()
    callback = MagicMock(spec=CallbackQuery)
    callback.data = f'ibill:paid:{node.uuid}:{int(node.next_billing_at.timestamp())}'
    callback.from_user = SimpleNamespace(id=1, is_bot=False, username='admin')
    callback.message = message
    callback.answer = AsyncMock()
    callback.bot = MagicMock()
    callback.bot.edit_message_reply_markup = AsyncMock()

    await handlers.handle_paid(callback)
    while handlers._background_tasks:
        await asyncio.gather(*list(handlers._background_tasks))
    return callback


async def test_paid_on_untracked_node_is_not_lost(memory_store, make_harness, monkeypatch):
    """Нода ещё не встречалась поллеру (автоучёт был выключен): «Оплатил» всё равно даёт ровно одну оплату."""
    node = _node(next_at=NOV_24)
    h = make_harness([node])

    callback = await _press_paid(h, monkeypatch, node)

    callback.answer.assert_awaited_once_with('Отмечено ✓')
    (pending,) = memory_store.records.values()
    assert (pending.status, pending.old_next_billing_at, pending.new_next_billing_at) == ('pending', NOV_24, DEC_24)
    (_, keyboard), *_ = h.messages
    assert keyboard.inline_keyboard[0][0].callback_data == f'ibill:price:{pending.id}'
    callback.message.reply.assert_not_awaited()

    await h.service.set_price_and_record(pending.id, Decimal(850), 'RUB')
    await h.service.tick()

    assert h.api.posts == [('p1', 850.0, BILLED_NOV_22)]
    assert memory_store.records[pending.id].status == 'recorded'


async def test_paid_on_tracked_priced_node_posts_once(memory_store, make_harness, monkeypatch):
    await _seed(memory_store, '850', 'RUB')
    node = _node(next_at=NOV_24)
    h = make_harness([node])

    await _press_paid(h, monkeypatch, node)
    await h.service.tick()

    assert h.api.posts == [('p1', 850.0, BILLED_NOV_22)]
