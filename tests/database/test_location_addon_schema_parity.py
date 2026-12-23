"""Свежая установка и обновлённая миграциями ``zanity_0002``/``zanity_0003`` приходят к одной схеме опции «Премиум-локация»."""

from __future__ import annotations

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base, LocationAddon


VERSIONS = pathlib.Path(__file__).resolve().parents[2] / 'migrations/alembic/versions'
TABLE = LocationAddon.__tablename__


PAUSE_COLUMNS = ('paused_at', 'paused_remaining_seconds', 'used_offset_bytes', 'resume_notice_pending')


def _migration(name: str = 'z0002_location_addon'):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine, fn) -> None:
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            fn()


def _new_engine(path: pathlib.Path):
    engine = sa.create_engine(f'sqlite:///{path}')
    with engine.begin() as conn:
        conn.execute(sa.text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
        conn.execute(sa.text('CREATE TABLE subscriptions (id INTEGER PRIMARY KEY)'))
    return engine


def _snapshot(engine) -> dict:
    inspector = sa.inspect(engine)
    return {
        'columns': {c['name']: (str(c['type']).upper(), c['nullable']) for c in inspector.get_columns(TABLE)},
        'pk': tuple(inspector.get_pk_constraint(TABLE)['constrained_columns']),
        'indexes': {i['name']: (tuple(i['column_names']), bool(i.get('unique'))) for i in inspector.get_indexes(TABLE)},
        'fks': sorted(
            (tuple(fk['constrained_columns']), fk['referred_table'], fk['options'].get('ondelete'))
            for fk in inspector.get_foreign_keys(TABLE)
        ),
    }


@pytest.fixture
def both(tmp_path):
    fresh = _new_engine(tmp_path / 'fresh.db')
    Base.metadata.create_all(fresh, tables=[LocationAddon.__table__], checkfirst=True)
    upgraded = _new_engine(tmp_path / 'upgraded.db')
    _run(upgraded, _migration().upgrade)
    _run(upgraded, _migration('z0003_location_addon_pause').upgrade)
    return fresh, upgraded


def test_schema_matches(both) -> None:
    fresh, upgraded = both
    fresh_snap, upgraded_snap = _snapshot(fresh), _snapshot(upgraded)
    for part in ('columns', 'pk', 'indexes', 'fks'):
        assert fresh_snap[part] == upgraded_snap[part], f'{part}: свежая и обновлённая различаются'


def test_subscription_gets_addon_squads_column(both) -> None:
    _, upgraded = both
    columns = {c['name']: c for c in sa.inspect(upgraded).get_columns('subscriptions')}
    assert 'addon_squads' in columns and columns['addon_squads']['nullable']


def test_one_addon_per_subscription(both) -> None:
    _, upgraded = both
    indexes = _snapshot(upgraded)['indexes']
    assert indexes['ix_location_addons_subscription_id'] == (('subscription_id',), True)


def test_upgrade_is_idempotent(both) -> None:
    _, upgraded = both
    before = _snapshot(upgraded)
    _run(upgraded, _migration().upgrade)
    assert _snapshot(upgraded) == before


def test_downgrade_removes_table_and_column(both) -> None:
    _, upgraded = both
    _run(upgraded, _migration().downgrade)
    assert TABLE not in sa.inspect(upgraded).get_table_names()
    assert 'addon_squads' not in {c['name'] for c in sa.inspect(upgraded).get_columns('subscriptions')}


def test_pause_columns_present(both) -> None:
    _, upgraded = both
    columns = _snapshot(upgraded)['columns']
    assert all(name in columns for name in PAUSE_COLUMNS)
    assert columns['paused_at'][1] and columns['paused_remaining_seconds'][1]
    assert not columns['used_offset_bytes'][1] and not columns['resume_notice_pending'][1]


def test_pause_upgrade_is_idempotent(both) -> None:
    _, upgraded = both
    before = _snapshot(upgraded)
    _run(upgraded, _migration('z0003_location_addon_pause').upgrade)
    assert _snapshot(upgraded) == before


def test_pause_downgrade_drops_columns(both) -> None:
    _, upgraded = both
    _run(upgraded, _migration('z0003_location_addon_pause').downgrade)
    assert TABLE in sa.inspect(upgraded).get_table_names()
    assert not set(PAUSE_COLUMNS) & set(_snapshot(upgraded)['columns'])
