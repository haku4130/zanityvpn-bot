from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.external.remnawave_api import InfraBillingNode


NOV_24 = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)
DEC_24 = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)


def _node(uuid: str = 'b1', next_at: datetime = DEC_24) -> InfraBillingNode:
    return InfraBillingNode(
        uuid=uuid,
        node_uuid='n1',
        provider_uuid='p1',
        provider_name='HostA',
        label='NODE-1',
        next_billing_at=next_at,
    )


async def _seed(store, amount: str | None, currency: str | None, seen: datetime = NOV_24, uuid: str = 'b1') -> None:
    await store.upsert_seen(uuid, 'NODE-1', seen)
    if amount is not None:
        await store.set_price(uuid, Decimal(amount), currency)


def _callbacks(keyboard) -> list[str]:
    return [button.callback_data for row in keyboard.inline_keyboard for button in row]


async def test_first_sight_records_nothing(memory_store, make_harness):
    h = make_harness([_node(next_at=NOV_24)])

    await h.service.tick()

    assert h.api.posts == []
    assert h.messages == []
    row = await memory_store.get_price('b1')
    assert row.last_seen_next_billing_at == NOV_24
    assert row.label == 'NODE-1'


async def test_month_shift_records_once_rub(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node(next_at=DEC_24)])

    await h.service.tick()

    assert h.api.posts == [('p1', 850.0, datetime(2026, 11, 22, 9, 0, tzinfo=UTC))]
    assert h.api.history[0]['billedAt'] == '2026-11-22T09:00:00.000Z'
    (record,) = memory_store.records.values()
    assert record.status == 'recorded'
    assert record.history_uuid == h.api.history[0]['uuid']
    assert record.amount_rub == Decimal('850.00')
    assert record.months == 1
    assert record.fx_rate is None
    assert record.paid_on == date(2026, 11, 22)
    assert record.old_next_billing_at == NOV_24
    assert record.new_next_billing_at == DEC_24
    assert (await memory_store.get_price('b1')).last_seen_next_billing_at == DEC_24
    assert h.rate_calls == []

    assert len(h.messages) == 1
    text, keyboard = h.messages[0]
    assert '✅ <b>Оплата учтена</b>' in text
    assert '<code>NODE-1</code> (HostA)' in text
    assert '<b>850 ₽</b> · 1 мес' in text
    assert 'Следующая оплата: 24.12.2026' in text
    assert _callbacks(keyboard) == [f'ibill:fix:{record.id}', f'ibill:undo:{record.id}']


async def test_three_month_shift_multiplies(memory_store, make_harness):
    await _seed(memory_store, '350', 'RUB')
    h = make_harness([_node(next_at=datetime(2027, 2, 24, 1, 0, tzinfo=UTC))])

    await h.service.tick()

    assert [post[1] for post in h.api.posts] == [1050.0]
    (record,) = memory_store.records.values()
    assert record.months == 3
    assert record.amount_rub == Decimal('1050.00')
    assert '· 3 мес' in h.messages[0][0]


async def test_three_month_usd_stores_total_source_amount(memory_store, make_harness):
    await _seed(memory_store, '4.25', 'USD')
    h = make_harness([_node(next_at=datetime(2027, 2, 24, 1, 0, tzinfo=UTC))], rate=Decimal(80))

    await h.service.tick()

    (record,) = memory_store.records.values()
    assert (record.source_amount, record.amount_rub) == (Decimal('12.75'), Decimal('1020.00'))
    assert '<b>1 020 ₽</b> ($12.75 × 80,00 ₽, ЦБ на 22.11) · 3 мес' in h.messages[0][0]


async def test_usd_converted_by_cbr_on_paid_on(memory_store, make_harness):
    await _seed(memory_store, '4.25', 'USD')
    h = make_harness([_node(next_at=DEC_24)], rate=Decimal('81.2345'))

    await h.service.tick()

    assert h.rate_calls == [date(2026, 11, 22)]
    assert [post[1] for post in h.api.posts] == [345.25]
    (record,) = memory_store.records.values()
    assert record.amount_rub == Decimal('345.25')
    assert record.fx_rate == Decimal('81.2345')
    assert record.source_amount == Decimal('4.25')
    assert record.source_currency == 'USD'
    text = h.messages[0][0]
    assert '<b>345,25 ₽</b> ($4.25 × 81,23 ₽, ЦБ на 22.11) · 1 мес' in text


async def test_small_or_backward_shift_only_updates_seen(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    later_same_day = datetime(2026, 11, 24, 21, 0, tzinfo=UTC)
    h = make_harness([_node(next_at=later_same_day)])

    await h.service.tick()
    assert (await memory_store.get_price('b1')).last_seen_next_billing_at == later_same_day

    backward = datetime(2026, 11, 20, 1, 0, tzinfo=UTC)
    h.set_node_date(backward)
    await h.service.tick()

    assert h.api.posts == []
    assert h.messages == []
    assert memory_store.records == {}
    assert (await memory_store.get_price('b1')).last_seen_next_billing_at == backward


async def test_recreated_billing_node_is_first_sight(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB', uuid='b-old')
    h = make_harness([_node(uuid='b-new', next_at=DEC_24)])

    await h.service.tick()

    assert h.api.posts == []
    assert h.messages == []
    assert (await memory_store.get_price('b-new')).last_seen_next_billing_at == DEC_24


async def test_repeat_tick_after_record_no_duplicate(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node(next_at=DEC_24)])

    await h.service.tick()
    await h.service.tick()

    assert len(h.api.posts) == 1
    assert len(memory_store.records) == 1
    assert len(h.messages) == 1


async def test_no_price_creates_pending_and_notifies(memory_store, make_harness):
    await _seed(memory_store, None, None)
    h = make_harness([_node(next_at=DEC_24)])

    await h.service.tick()

    assert h.api.posts == []
    (record,) = memory_store.records.values()
    assert record.status == 'pending'
    assert record.history_uuid is None
    assert record.amount_rub is None
    assert record.months == 1
    assert record.paid_on == date(2026, 11, 22)
    assert (await memory_store.get_price('b1')).last_seen_next_billing_at == DEC_24

    assert len(h.messages) == 1
    text, keyboard = h.messages[0]
    assert '💳 <b>Оплата отмечена, но не учтена</b>' in text
    assert '<code>NODE-1</code> (HostA)' in text
    assert 'Следующая оплата: 24.12.2026' in text
    assert 'Цена ноды не задана.' in text
    assert _callbacks(keyboard) == [f'ibill:price:{record.id}']

    await h.service.tick()
    assert len(memory_store.records) == 1
    assert len(h.messages) == 1


async def test_fx_unavailable_defers_without_touching_seen(memory_store, make_harness):
    await _seed(memory_store, '4.25', 'USD')
    h = make_harness([_node(next_at=DEC_24)], rate_error=True)
    start = h.now

    await h.service.tick()

    assert h.api.posts == []
    assert h.messages == []
    assert memory_store.records == {}
    assert (await memory_store.get_price('b1')).last_seen_next_billing_at == NOV_24

    h.now = start + timedelta(seconds=3601)
    await h.service.tick()
    assert len(h.messages) == 1
    text, keyboard = h.messages[0]
    assert text == ('⚠️ Не удалось получить курс ЦБ для оплаты <code>NODE-1</code> — запись отложена, повторю позже.')
    assert keyboard is None

    h.now = start + timedelta(seconds=7200)
    await h.service.tick()
    assert len(h.messages) == 1
    assert h.api.posts == []
    assert (await memory_store.get_price('b1')).last_seen_next_billing_at == NOV_24

    # Курс появился — запись проходит обычным путём
    h.rate_error = False
    await h.service.tick()
    assert len(h.api.posts) == 1
    assert memory_store.records[1].status == 'recorded'


async def test_post_failure_keeps_posting_without_notify(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node(next_at=DEC_24)])
    h.api.fail_post = True

    await h.service.tick()

    (record,) = memory_store.records.values()
    assert record.status == 'posting'
    assert record.history_uuid is None
    assert record.amount_rub == Decimal('850.00')
    assert (await memory_store.get_price('b1')).last_seen_next_billing_at == DEC_24
    assert h.messages == []

    # Следующий тик повторяет POST через сверку записей 'posting'
    await h.service.tick()
    assert len(h.api.posts) == 2
    assert len(memory_store.records) == 1
    assert memory_store.records[1].status == 'posting'
    assert h.messages == []


async def test_ambiguous_history_match_records_without_uuid(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node(next_at=DEC_24)])
    h.api.post_extra_copies = 1

    await h.service.tick()

    (record,) = memory_store.records.values()
    assert record.status == 'recorded'
    assert record.history_uuid is None
    assert len(h.messages) == 1


async def test_history_match_ignores_old_identical_record(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node(next_at=DEC_24)])
    h.api.history.append({'uuid': 'old', 'providerUuid': 'p1', 'amount': '850.00', 'billedAt': '2026-11-22T09:00:00Z'})

    await h.service.tick()

    (record,) = memory_store.records.values()
    assert record.history_uuid not in (None, 'old')


async def test_process_node_handles_only_that_node(memory_store, make_harness):
    await _seed(memory_store, '850', 'RUB')
    await _seed(memory_store, '350', 'RUB', uuid='b2')
    h = make_harness([_node(next_at=DEC_24), _node(uuid='b2', next_at=DEC_24)])

    await h.service.process_node('b1')

    assert [post[1] for post in h.api.posts] == [850.0]
    assert (await memory_store.get_price('b2')).last_seen_next_billing_at == NOV_24


async def test_start_without_flag_does_not_run(memory_store, make_harness, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_ENABLED', False)
    h = make_harness([])

    await h.service.start()

    assert not h.service.is_running()


async def test_start_with_flag_runs_and_stops(memory_store, make_harness, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_ENABLED', True)
    h = make_harness([_node(next_at=NOV_24)])

    await h.service.start()
    assert h.service.is_running()
    await h.service.stop()

    assert not h.service.is_running()


async def test_paid_on_is_first_noticed_day_across_midnight(memory_store, make_harness):
    await _seed(memory_store, '4.25', 'USD')
    h = make_harness([_node(next_at=DEC_24)], rate_error=True)
    h.now = datetime(2026, 11, 22, 20, 55, tzinfo=UTC)  # 23:55 МСК

    await h.service.tick()
    assert memory_store.records == {}

    h.now = datetime(2026, 11, 22, 21, 5, tzinfo=UTC)  # 00:05 МСК следующего дня
    h.rate_error = False
    await h.service.tick()

    assert h.rate_calls == [date(2026, 11, 22), date(2026, 11, 22)]
    assert h.api.posts == [('p1', 345.25, datetime(2026, 11, 22, 9, 0, tzinfo=UTC))]
    (record,) = memory_store.records.values()
    assert record.paid_on == date(2026, 11, 22)


async def test_currency_is_normalized_to_upper(memory_store, make_harness):
    await _seed(memory_store, '4.25', 'usd')
    h = make_harness([_node(next_at=DEC_24)])

    await h.service.tick()

    (record,) = memory_store.records.values()
    assert (record.status, record.source_currency, record.amount_rub) == ('recorded', 'USD', Decimal('345.25'))


async def test_unknown_currency_notifies_once_and_defers(memory_store, make_harness):
    await _seed(memory_store, '10', 'EUR')
    h = make_harness([_node(next_at=DEC_24)])

    assert await h.service.process_node('b1') == 'deferred'
    await h.service.tick()

    assert h.api.posts == []
    assert memory_store.records == {}
    assert (await memory_store.get_price('b1')).last_seen_next_billing_at == NOV_24
    assert h.messages == [
        (
            '⚠️ Неизвестная валюта цены <code>EUR</code> у <code>NODE-1</code> — оплата не записана, задай цену заново.',
            None,
        )
    ]


async def test_process_node_outcomes(memory_store, make_harness):
    h = make_harness([_node(next_at=NOV_24)])
    assert await h.service.process_node('b1') == 'noop'  # первая встреча
    assert await h.service.process_node('missing') == 'noop'

    await memory_store.set_price('b1', Decimal(850), 'RUB')
    h.set_node_date(DEC_24)
    assert await h.service.process_node('b1') == 'recorded'
    assert await h.service.process_node('b1') == 'noop'

    await _seed(memory_store, None, None, uuid='b2')
    await _seed(memory_store, '4.25', 'USD', uuid='b3')
    await _seed(memory_store, '350', 'RUB', uuid='b4')
    h.api.nodes += [_node(uuid='b2'), _node(uuid='b3'), _node(uuid='b4')]
    assert await h.service.process_node('b2') == 'pending'

    h.rate_error = True
    assert await h.service.process_node('b3') == 'deferred'

    h.api.fail_post = True
    assert await h.service.process_node('b4') == 'failed'


async def test_process_node_after_paid_counts_concurrent_record(memory_store, make_harness):
    """Тик успел записать оплату раньше обработки «Оплатил» — это не «оплата не записана»."""
    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node(next_at=DEC_24)])
    await h.service.tick()

    assert await h.service.process_node('b1') == 'noop'
    assert await h.service.process_node('b1', paid_next_billing_at=DEC_24) == 'recorded'
    assert len(h.api.posts) == 1


async def test_ensure_tracked_seeds_only_missing_row(memory_store, make_harness):
    h = make_harness([])

    await h.service.ensure_tracked(_node(next_at=NOV_24))
    row = await memory_store.get_price('b1')
    assert (row.label, row.amount, row.last_seen_next_billing_at) == ('NODE-1', None, NOV_24)

    await memory_store.set_price('b1', Decimal(850), 'RUB')
    await h.service.ensure_tracked(_node(next_at=DEC_24))
    row = await memory_store.get_price('b1')
    assert (row.amount, row.last_seen_next_billing_at) == (Decimal(850), NOV_24)


async def test_schedule_restart_before_bot_wiring_does_nothing(memory_store, make_harness, monkeypatch):
    """На старте initialize() применяет настройки из БД раньше main.py — запуск остаётся за main.py."""
    from app.config import settings

    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_ENABLED', True)
    h = make_harness([_node(next_at=NOV_24)])

    assert h.service.schedule_restart() is None
    assert not h.service.is_running()


async def test_schedule_restart_follows_flag(memory_store, make_harness, monkeypatch):
    from app.config import settings

    h = make_harness([_node(next_at=NOV_24)])
    h.service.bot = object()

    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_ENABLED', True)
    await h.service.schedule_restart()
    assert h.service.is_running()

    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_ENABLED', False)
    await h.service.schedule_restart()
    assert not h.service.is_running()


async def test_concurrent_starts_leave_single_loop(memory_store, make_harness, monkeypatch):
    import asyncio

    from app.config import settings

    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_ENABLED', True)
    h = make_harness([_node(next_at=NOV_24)])

    await asyncio.gather(h.service.start(), h.service.start(), h.service.start())

    loops = [t for t in asyncio.all_tasks() if t.get_coro().__qualname__.endswith('._loop') and not t.done()]
    assert len(loops) == 1
    await h.service.stop()
    assert not h.service.is_running()


async def test_settings_change_restarts_autorecord(monkeypatch):
    from unittest.mock import MagicMock

    from app.services.infra_billing.autorecord_service import infra_billing_autorecord_service
    from app.services.system_settings_service import bot_configuration_service

    restart = MagicMock()
    monkeypatch.setattr(infra_billing_autorecord_service, 'schedule_restart', restart)
    monkeypatch.setattr(bot_configuration_service, '_env_override_keys', set())
    monkeypatch.setattr(bot_configuration_service, '_overrides_raw', {})
    monkeypatch.setattr(bot_configuration_service, '_is_env_override', classmethod(lambda cls, key: False))
    from app.config import settings

    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_ENABLED', False)
    monkeypatch.setattr(settings, 'INFRA_BILLING_AUTORECORD_INTERVAL_SECONDS', 300)

    bot_configuration_service._apply_to_settings('INFRA_BILLING_AUTORECORD_ENABLED', True)
    bot_configuration_service._apply_to_settings('INFRA_BILLING_AUTORECORD_INTERVAL_SECONDS', 600)
    bot_configuration_service._apply_to_settings('SUPPORT_USERNAME', settings.SUPPORT_USERNAME)

    assert settings.INFRA_BILLING_AUTORECORD_ENABLED is True
    assert restart.call_count == 2


async def test_repeated_posting_failure_logged_as_error_once(memory_store, make_harness):
    from structlog.testing import capture_logs

    await _seed(memory_store, '850', 'RUB')
    h = make_harness([_node(next_at=DEC_24)])
    h.api.fail_post = True

    with capture_logs() as logs:
        for _ in range(3):
            await h.service.tick()
    posting = [log for log in logs if log['event'] == 'Автоучёт оплат: не удалось записать оплату в панель']
    assert [log['log_level'] for log in posting] == ['error', 'warning', 'warning']

    # Сбой другой записи — снова error
    h.api.fail_post = False
    await h.service.tick()
    assert memory_store.records[1].status == 'recorded'
    await _add_posting_record(memory_store)
    h.api.fail_post = True
    with capture_logs() as logs:
        await h.service.tick()
    posting = [log for log in logs if log['event'] == 'Автоучёт оплат: не удалось записать оплату в панель']
    assert [log['log_level'] for log in posting] == ['error']


async def _add_posting_record(store) -> int:
    return await store.add_record(
        status='posting',
        billing_node_uuid='b1',
        provider_uuid='p1',
        label='NODE-1',
        months=1,
        paid_on=date(2026, 12, 22),
        old_next_billing_at=DEC_24,
        new_next_billing_at=DEC_24 + timedelta(days=31),
        source_amount=Decimal(850),
        source_currency='RUB',
        amount_rub=Decimal('850.00'),
    )


async def test_repeated_loop_error_logged_as_error_once(memory_store, make_harness, monkeypatch):
    import asyncio

    from structlog.testing import capture_logs

    import app.services.infra_billing.autorecord_service as module

    h = make_harness([])
    calls = 0

    async def failing_tick():
        nonlocal calls
        calls += 1
        if calls == 3:
            return
        if calls == 5:
            raise asyncio.CancelledError
        raise RuntimeError('panel down')

    async def no_sleep(_):
        return None

    monkeypatch.setattr(h.service, 'tick', failing_tick)
    monkeypatch.setattr(module.asyncio, 'sleep', no_sleep)
    with capture_logs() as logs:
        try:
            await h.service._loop()
        except asyncio.CancelledError:
            pass

    loop_logs = [log for log in logs if log['event'] == 'Ошибка автоучёта оплат серверов']
    # 1-й и 2-й тик — одна ошибка (error, warning), 3-й успешный сбрасывает, 4-й снова error
    assert [log['log_level'] for log in loop_logs] == ['error', 'warning', 'error']
