"""Общие фикстуры не должны глобально менять компиляцию типов на SQLite."""

from sqlalchemy import BigInteger
from sqlalchemy.dialects import sqlite

import tests.fixtures.sqlite_memory  # noqa: F401


def test_bigint_still_compiles_to_bigint_on_sqlite():
    assert BigInteger().compile(dialect=sqlite.dialect()) == 'BIGINT'
