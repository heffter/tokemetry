"""Whoever changes stored usage or its costs takes turns (Task 84).

An upload, the cost worker and a repricing each read a whole batch and decide by
what they read. Another one that commits between that and the write would be
overwritten, or an event would end up with two active costs. So all of them take
this lock before they read; it is held until the transaction ends.
"""

from __future__ import annotations

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from tokemetry_server.db import models

#: Key of the Postgres advisory lock.
_LOCK_KEY = 0x746B6D02


async def lock_ledger(session: AsyncSession) -> None:
    """Wait for the other writers, and keep them waiting until the commit.

    Call it before reading what the transaction decides by, and before writing
    anything else, so that no two transactions wait for each other.
    """
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})
        return
    # SQLite has one writer. Any write statement makes this transaction it, also
    # one that finds no row; the driver begins the transaction with it.
    setting = models.AppSetting
    await session.execute(
        update(setting)
        .where(setting.key == "")
        .values(value="")
        .execution_options(synchronize_session=False)
    )
