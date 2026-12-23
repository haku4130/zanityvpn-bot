"""Миграция zanity_0001 на настоящем PostgreSQL: схема совпадает с моделями, откат и повтор работают."""

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.database.models import Base, InfraBillingNodePrice, InfraBillingRecord
from tests.fixtures.postgres_db import postgres_engine


pytestmark = pytest.mark.postgres

VERSIONS = pathlib.Path(__file__).resolve().parents[2] / 'migrations/alembic/versions'
TABLES = [InfraBillingNodePrice.__table__, InfraBillingRecord.__table__]
NAMES = [t.name for t in TABLES]


def _migration():
    spec = importlib.util.spec_from_file_location('mz0001', VERSIONS / 'z0001_infra_billing_autorecord.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(conn, fn) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        fn()


def _drop(conn) -> None:
    conn.execute(sa.text('DROP TABLE IF EXISTS infra_billing_records, infra_billing_node_prices CASCADE'))


def _snapshot(conn) -> dict:
    inspector = sa.inspect(conn)
    result = {}
    for name in NAMES:
        columns = {c['name']: (str(c['type']).upper(), c['nullable']) for c in inspector.get_columns(name)}
        indexes = {i['name']: (tuple(i['column_names']), bool(i.get('unique'))) for i in inspector.get_indexes(name)}
        pk = tuple(inspector.get_pk_constraint(name)['constrained_columns'])
        defs = {
            row[0]: row[1]
            for row in conn.execute(
                sa.text('SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :t'), {'t': name}
            )
        }
        result[name] = {
            'columns': columns,
            'indexes': indexes,
            'pk': pk,
            'partial': defs.get('uq_infra_billing_records_active'),
        }
    return result


async def test_migration_matches_models_and_roundtrips(postgres_database) -> None:
    module = _migration()
    async with postgres_engine(postgres_database) as engine:
        async with engine.begin() as conn:
            await conn.run_sync(_drop)
            await conn.run_sync(lambda c: _run(c, module.upgrade))
            migrated = await conn.run_sync(_snapshot)

            await conn.run_sync(lambda c: _run(c, module.upgrade))  # идемпотентность
            assert await conn.run_sync(_snapshot) == migrated

            await conn.run_sync(lambda c: _run(c, module.downgrade))
            left = await conn.run_sync(lambda c: sa.inspect(c).get_table_names())
            assert not set(NAMES) & set(left)

            await conn.run_sync(lambda c: _run(c, module.upgrade))
            assert await conn.run_sync(_snapshot) == migrated

            await conn.run_sync(_drop)
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=TABLES))
            fresh = await conn.run_sync(_snapshot)

    for name in NAMES:
        assert migrated[name]['columns'].keys() == fresh[name]['columns'].keys()
        assert migrated[name]['columns'] == fresh[name]['columns']
        assert migrated[name]['pk'] == fresh[name]['pk']
        assert migrated[name]['indexes'] == fresh[name]['indexes']
    partial = migrated['infra_billing_records']['partial']
    assert 'UNIQUE' in partial and "'pending'" in partial and "'recorded'" in partial
    assert fresh['infra_billing_records']['partial'] == partial
