"""таблицы автозаписи оплат серверов (Infra billing)

Revision ID: zanity_0001
Revises: 0143
Create Date: 2026-11-22

infra_billing_node_prices хранит цену биллинг-ноды и последнюю замеченную дату
следующей оплаты; infra_billing_records — журнал автозаписей оплат. Частичный
уникальный индекс не даёт записать одну и ту же оплату дважды, пока прежняя
запись не отменена или исправлена.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'zanity_0001'
down_revision: Union[str, None] = '0143'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(table: str) -> bool:
    return table in sa.inspect(op.get_bind()).get_table_names()


def _has_index(table: str, index: str) -> bool:
    return index in [i['name'] for i in sa.inspect(op.get_bind()).get_indexes(table)]


def upgrade() -> None:
    if not _has_table('infra_billing_node_prices'):
        op.create_table(
            'infra_billing_node_prices',
            sa.Column('billing_node_uuid', sa.String(36), primary_key=True),
            sa.Column('label', sa.String(255), nullable=False),
            sa.Column('amount', sa.Numeric(12, 2), nullable=True),
            sa.Column('currency', sa.String(3), nullable=True),
            sa.Column('last_seen_next_billing_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        )

    if not _has_table('infra_billing_records'):
        op.create_table(
            'infra_billing_records',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('billing_node_uuid', sa.String(36), nullable=False),
            sa.Column('provider_uuid', sa.String(36), nullable=False),
            sa.Column('label', sa.String(255), nullable=False),
            sa.Column('status', sa.String(16), nullable=False),
            sa.Column('history_uuid', sa.String(36), nullable=True),
            sa.Column('months', sa.Integer(), nullable=False),
            sa.Column('source_amount', sa.Numeric(12, 2), nullable=True),
            sa.Column('source_currency', sa.String(3), nullable=True),
            sa.Column('fx_rate', sa.Numeric(12, 4), nullable=True),
            sa.Column('amount_rub', sa.Numeric(12, 2), nullable=True),
            sa.Column('paid_on', sa.Date(), nullable=False),
            sa.Column('old_next_billing_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('new_next_billing_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        )

    if not _has_index('infra_billing_records', 'ix_infra_billing_records_id'):
        op.create_index('ix_infra_billing_records_id', 'infra_billing_records', ['id'])
    if not _has_index('infra_billing_records', 'ix_infra_billing_records_billing_node_uuid'):
        op.create_index('ix_infra_billing_records_billing_node_uuid', 'infra_billing_records', ['billing_node_uuid'])
    if not _has_index('infra_billing_records', 'uq_infra_billing_records_active'):
        op.create_index(
            'uq_infra_billing_records_active',
            'infra_billing_records',
            ['billing_node_uuid', 'new_next_billing_at'],
            unique=True,
            postgresql_where=sa.text("status IN ('pending','posting','recorded')"),
        )


def downgrade() -> None:
    if _has_table('infra_billing_records'):
        op.drop_table('infra_billing_records')
    if _has_table('infra_billing_node_prices'):
        op.drop_table('infra_billing_node_prices')
