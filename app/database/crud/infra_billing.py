from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import InfraBillingNodePrice, InfraBillingRecord


ACTIVE_STATUSES = ('pending', 'posting', 'recorded')


async def get_price(db: AsyncSession, uuid: str) -> InfraBillingNodePrice | None:
    return await db.get(InfraBillingNodePrice, uuid)


async def upsert_seen(db: AsyncSession, uuid: str, label: str, next_billing_at: datetime) -> None:
    row = await db.get(InfraBillingNodePrice, uuid)
    if row is None:
        db.add(InfraBillingNodePrice(billing_node_uuid=uuid, label=label, last_seen_next_billing_at=next_billing_at))
    else:
        row.label = label
        row.last_seen_next_billing_at = next_billing_at
    await db.flush()


async def set_price(db: AsyncSession, uuid: str, amount: Decimal, currency: str) -> None:
    row = await db.get(InfraBillingNodePrice, uuid)
    if row is None:
        raise LookupError(f'нет строки цены для {uuid}')
    row.amount = amount
    row.currency = currency
    await db.flush()


async def add_record(db: AsyncSession, **fields: Any) -> InfraBillingRecord:
    record = InfraBillingRecord(**fields)
    db.add(record)
    await db.flush()
    return record


async def get_record(db: AsyncSession, record_id: int) -> InfraBillingRecord | None:
    return await db.get(InfraBillingRecord, record_id)


async def update_record(db: AsyncSession, record_id: int, **fields: Any) -> None:
    values = {**fields, 'updated_at': datetime.now().astimezone()}
    result = await db.execute(update(InfraBillingRecord).where(InfraBillingRecord.id == record_id).values(**values))
    if result.rowcount == 0:
        raise LookupError(f'нет записи {record_id}')


async def list_records(db: AsyncSession, status: str) -> list[InfraBillingRecord]:
    result = await db.execute(
        select(InfraBillingRecord).where(InfraBillingRecord.status == status).order_by(InfraBillingRecord.id)
    )
    return list(result.scalars().all())


async def has_active_record(db: AsyncSession, uuid: str, new_next_billing_at: datetime) -> bool:
    result = await db.execute(
        select(InfraBillingRecord.id)
        .where(
            InfraBillingRecord.billing_node_uuid == uuid,
            InfraBillingRecord.new_next_billing_at == new_next_billing_at,
            InfraBillingRecord.status.in_(ACTIVE_STATUSES),
        )
        .limit(1)
    )
    return result.first() is not None
