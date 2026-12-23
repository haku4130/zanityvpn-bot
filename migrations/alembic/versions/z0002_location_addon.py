"""опция «Премиум-локация»

Revision ID: zanity_0002
Revises: zanity_0001
Create Date: 2026-12-09

subscriptions.addon_squads — сквады платных опций, location_addons — сама опция (срок, лимит ГБ, учёт).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'zanity_0002'
down_revision: Union[str, None] = 'zanity_0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(table: str) -> bool:
    return table in sa.inspect(op.get_bind()).get_table_names()


def _has_column(table: str, column: str) -> bool:
    return column in [c['name'] for c in sa.inspect(op.get_bind()).get_columns(table)]


def _has_index(table: str, index: str) -> bool:
    return index in [i['name'] for i in sa.inspect(op.get_bind()).get_indexes(table)]


def _index(name: str, table: str, columns: list[str], unique: bool = False) -> None:
    if not _has_index(table, name):
        op.create_index(name, table, columns, unique=unique)


def upgrade() -> None:
    if not _has_column('subscriptions', 'addon_squads'):
        op.add_column('subscriptions', sa.Column('addon_squads', sa.JSON(), nullable=True))

    if not _has_table('location_addons'):
        op.create_table(
            'location_addons',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column(
                'subscription_id',
                sa.Integer(),
                sa.ForeignKey('subscriptions.id', ondelete='CASCADE'),
                nullable=False,
            ),
            sa.Column('status', sa.String(16), nullable=False, server_default='active'),
            sa.Column('source', sa.String(16), nullable=False, server_default='purchase'),
            sa.Column('period_start', sa.DateTime(timezone=True), nullable=False),
            sa.Column('end_date', sa.DateTime(timezone=True), nullable=False),
            sa.Column('traffic_limit_gb', sa.Integer(), nullable=False, server_default='50'),
            sa.Column('extra_gb', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('baseline_bytes', sa.BigInteger(), nullable=False, server_default='0'),
            sa.Column('used_bytes', sa.BigInteger(), nullable=False, server_default='0'),
            sa.Column('usage_checked_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('autopay', sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column('warned_usage', sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column('reminded_expiry', sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
    _index('ix_location_addons_id', 'location_addons', ['id'])
    _index('ix_location_addons_user_id', 'location_addons', ['user_id'])
    _index('ix_location_addons_subscription_id', 'location_addons', ['subscription_id'], unique=True)


def downgrade() -> None:
    if _has_table('location_addons'):
        op.drop_table('location_addons')
    if _has_column('subscriptions', 'addon_squads'):
        op.drop_column('subscriptions', 'addon_squads')
