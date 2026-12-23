"""пауза опции «Премиум-локация»

Revision ID: zanity_0003
Revises: zanity_0002
Create Date: 2026-12-18

paused_at / paused_remaining_seconds — заморозка остатка срока, used_offset_bytes — вычет трафика, учтённого до паузы,
resume_notice_pending — отправить уведомление о возобновлении.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'zanity_0003'
down_revision: Union[str, None] = 'zanity_0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'location_addons'


def _has_column(table: str, column: str) -> bool:
    return column in [c['name'] for c in sa.inspect(op.get_bind()).get_columns(table)]


def _columns() -> list[sa.Column]:
    return [
        sa.Column('paused_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('paused_remaining_seconds', sa.Integer(), nullable=True),
        sa.Column('used_offset_bytes', sa.BigInteger(), nullable=False, server_default='0'),
        sa.Column('resume_notice_pending', sa.Boolean(), nullable=False, server_default=sa.false()),
    ]


def upgrade() -> None:
    for column in _columns():
        if not _has_column(TABLE, column.name):
            op.add_column(TABLE, column)


def downgrade() -> None:
    for column in reversed(_columns()):
        if _has_column(TABLE, column.name):
            op.drop_column(TABLE, column.name)
