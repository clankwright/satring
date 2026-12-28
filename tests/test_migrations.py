"""Startup schema migrations."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import DateTime, text

from app.database import Base, migrate_naive_timestamps
from tests.conftest import _make_db, _teardown_db


@pytest.mark.asyncio
async def test_naive_timestamps_become_timestamptz():
    """Old timestamp columns are converted as UTC, keeping values, NULLs and indexes."""
    engine, session = await _make_db()
    try:
        expected = {
            f"{t.name}.{c.name}" for t in Base.metadata.sorted_tables for c in t.columns
            if isinstance(c.type, DateTime)
        }
        index_sql = text("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() ORDER BY 1")
        async with engine.begin() as conn:
            for name in expected:
                table, col = name.split(".")
                await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE timestamp"))
            indexes = (await conn.execute(index_sql)).scalars().all()
            await conn.execute(text(
                "INSERT INTO services (id, name, slug, url, created_at) "
                "VALUES (1, 'Old', 'old', 'https://old.example.com', '2026-07-01 12:30:00.123456')"
            ))

        # The result must not depend on the session's time zone.
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL TIME ZONE 'America/Los_Angeles'"))
            assert set(await migrate_naive_timestamps(conn)) == expected

        async with engine.begin() as conn:
            created, dead_since = (await conn.execute(
                text("SELECT created_at, dead_since FROM services WHERE id = 1")
            )).one()
            assert created == datetime(2026, 7, 1, 12, 30, 0, 123456, tzinfo=timezone.utc)
            assert dead_since is None
            assert (await conn.execute(index_sql)).scalars().all() == indexes
            assert await migrate_naive_timestamps(conn) == []
    finally:
        await _teardown_db(engine, session)
