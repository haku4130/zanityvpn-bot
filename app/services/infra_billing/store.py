from dataclasses import dataclass, fields
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol

from app.database.crud import infra_billing as crud
from app.database.database import AsyncSessionLocal


@dataclass(frozen=True)
class PriceRow:
    billing_node_uuid: str
    label: str
    amount: Decimal | None
    currency: str | None
    last_seen_next_billing_at: datetime
    updated_at: datetime | None = None


@dataclass(frozen=True)
class RecordRow:
    id: int
    billing_node_uuid: str
    provider_uuid: str
    label: str
    status: str
    history_uuid: str | None
    months: int
    source_amount: Decimal | None
    source_currency: str | None
    fx_rate: Decimal | None
    amount_rub: Decimal | None
    paid_on: date
    old_next_billing_at: datetime
    new_next_billing_at: datetime
    created_at: datetime | None = None
    updated_at: datetime | None = None


class InfraBillingStore(Protocol):
    async def get_price(self, uuid: str) -> PriceRow | None: ...

    async def upsert_seen(self, uuid: str, label: str, next_billing_at: datetime) -> None: ...

    async def set_price(self, uuid: str, amount: Decimal, currency: str) -> None: ...

    async def add_record(self, **fields: Any) -> int: ...

    async def get_record(self, record_id: int) -> RecordRow | None: ...

    async def update_record(self, record_id: int, **fields: Any) -> None: ...

    async def list_records(self, status: str) -> list[RecordRow]: ...

    async def has_active_record(self, uuid: str, new_next_billing_at: datetime) -> bool: ...


def _to_row(model: Any, row_cls: type) -> Any:
    return row_cls(**{f.name: getattr(model, f.name) for f in fields(row_cls)})


class SqlInfraBillingStore:
    """Хранилище на PostgreSQL: каждый метод — своя короткая транзакция."""

    async def get_price(self, uuid: str) -> PriceRow | None:
        async with AsyncSessionLocal() as db:
            model = await crud.get_price(db, uuid)
            return _to_row(model, PriceRow) if model else None

    async def upsert_seen(self, uuid: str, label: str, next_billing_at: datetime) -> None:
        async with AsyncSessionLocal() as db:
            await crud.upsert_seen(db, uuid, label, next_billing_at)
            await db.commit()

    async def set_price(self, uuid: str, amount: Decimal, currency: str) -> None:
        async with AsyncSessionLocal() as db:
            await crud.set_price(db, uuid, amount, currency)
            await db.commit()

    async def add_record(self, **fields: Any) -> int:
        async with AsyncSessionLocal() as db:
            record = await crud.add_record(db, **fields)
            await db.commit()
            return record.id

    async def get_record(self, record_id: int) -> RecordRow | None:
        async with AsyncSessionLocal() as db:
            model = await crud.get_record(db, record_id)
            return _to_row(model, RecordRow) if model else None

    async def update_record(self, record_id: int, **fields: Any) -> None:
        async with AsyncSessionLocal() as db:
            await crud.update_record(db, record_id, **fields)
            await db.commit()

    async def list_records(self, status: str) -> list[RecordRow]:
        async with AsyncSessionLocal() as db:
            return [_to_row(m, RecordRow) for m in await crud.list_records(db, status)]

    async def has_active_record(self, uuid: str, new_next_billing_at: datetime) -> bool:
        async with AsyncSessionLocal() as db:
            return await crud.has_active_record(db, uuid, new_next_billing_at)
