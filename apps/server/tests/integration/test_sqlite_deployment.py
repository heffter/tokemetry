"""Running on SQLite in one container: connections, backups, and settled rollups."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from conftest import make_v1_event
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tokemetry_collector.uploader import Uploader
from tokemetry_core.projects import project_group
from tokemetry_server import app as app_module
from tokemetry_server import cli
from tokemetry_server.app import create_app
from tokemetry_server.config import Settings, get_settings
from tokemetry_server.db import models
from tokemetry_server.db.migrate import upgrade_to_head
from tokemetry_server.db.session import SQLITE_BUSY_TIMEOUT_MS, create_engine
from tokemetry_server.ops.sqlite_backup import (
    BackupError,
    backup_database,
    run_due_backup,
    sqlite_path,
)
from tokemetry_server.services.cost_worker import sweep_uncosted_costs
from tokemetry_server.services.rollups import rebuild_all_rollups, refresh_rollups_for_days

_NOW = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
_DAY = timedelta(days=1)


def _database(path: Path, rows: int = 3) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t (n INTEGER)")
        db.executemany("INSERT INTO t VALUES (?)", [(n,) for n in range(rows)])
        db.commit()


def _count(path: Path) -> int:
    with closing(sqlite3.connect(path)) as db:
        return int(db.execute("SELECT count(*) FROM t").fetchone()[0])


async def test_sqlite_connections_wait_and_do_not_block_readers(tmp_path: Path) -> None:
    engine = create_engine(Settings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'a.db'}"))
    try:
        async with engine.connect() as connection:
            mode = (await connection.execute(sa.text("PRAGMA journal_mode"))).scalar_one()
            wait = (await connection.execute(sa.text("PRAGMA busy_timeout"))).scalar_one()
    finally:
        await engine.dispose()
    assert mode == "wal"
    assert wait == SQLITE_BUSY_TIMEOUT_MS


def test_backup_includes_rows_that_are_only_in_the_wal(tmp_path: Path) -> None:
    source = tmp_path / "live.db"
    _database(source)
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO t VALUES (99)")
        writer.commit()
        backup_database(source, tmp_path / "out" / "copy.db")
    assert _count(tmp_path / "out" / "copy.db") == 4
    # One file: no -wal, -shm or partial copy that would have to travel along.
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["copy.db"]


def test_backup_never_overwrites_and_reports_a_missing_source(tmp_path: Path) -> None:
    source = tmp_path / "live.db"
    _database(source)
    taken = tmp_path / "taken.db"
    taken.write_text("mine")
    with pytest.raises(BackupError, match="already exists"):
        backup_database(source, taken)
    assert taken.read_text() == "mine"
    with pytest.raises(BackupError, match="no database"):
        backup_database(tmp_path / "typo.db", tmp_path / "x.db")
    assert not (tmp_path / "typo.db").exists()


def test_a_failed_backup_publishes_nothing(tmp_path: Path) -> None:
    source = tmp_path / "broken.db"
    source.write_bytes(b"this is not a database" * 100)
    with pytest.raises(BackupError):
        backup_database(source, tmp_path / "out" / "copy.db")
    assert list((tmp_path / "out").iterdir()) == []


def test_backups_follow_the_interval_and_keep_the_newest(tmp_path: Path) -> None:
    source = tmp_path / "live.db"
    _database(source)
    out = tmp_path / "backups"
    out.mkdir()
    (out / "tokemetry-before-upgrade.db").write_text("made by hand")
    (out / "tokemetry-20260101T000000Z.db.partial").write_text("interrupted")

    made = [run_due_backup(source, out, _DAY, 2, _NOW + n * _DAY) for n in range(4)]
    again = run_due_backup(source, out, _DAY, 2, _NOW + 3 * _DAY + timedelta(hours=23))

    assert all(made)
    assert again is None
    assert sorted(p.name for p in out.iterdir()) == [
        "tokemetry-20260712T120000Z.db",
        "tokemetry-20260713T120000Z.db",
        "tokemetry-before-upgrade.db",
    ]


def test_sqlite_path_only_for_files() -> None:
    assert sqlite_path("sqlite+aiosqlite:////data/tokemetry.db") == Path("/data/tokemetry.db")
    assert sqlite_path("sqlite+aiosqlite:///:memory:") is None
    assert sqlite_path("postgresql+asyncpg://u:p@db/tokemetry") is None


def test_server_takes_a_backup_on_start(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'live.db').as_posix()}",
        backup_dir=backups,
        api_bootstrap_token="tkm_test",
    )
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/health").status_code == 200
        _wait_for(lambda: bool(list(backups.glob("tokemetry-*.db"))))
    (copy,) = backups.glob("tokemetry-*.db")
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute("SELECT count(*) FROM providers").fetchone()[0] > 0


def _wait_for(condition: Callable[[], bool], seconds: float = 20.0) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)


def test_backup_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "live.db"
    _database(source)
    monkeypatch.setenv("TOKEMETRY_DATABASE_URL", f"sqlite+aiosqlite:///{source.as_posix()}")
    get_settings.cache_clear()
    try:
        cli.main(["backup", "--to", str(tmp_path / "copy.db")])
        assert _count(tmp_path / "copy.db") == 3
        assert "checked" in capsys.readouterr().out
        with pytest.raises(SystemExit, match="already exists"):
            cli.main(["backup", "--to", str(tmp_path / "copy.db")])
    finally:
        get_settings.cache_clear()


async def _rollups(session: AsyncSession) -> dict[str, models.DailyRollup]:
    rows = (await session.execute(sa.select(models.DailyRollup))).scalars().all()
    return {f"{row.provenance}:{row.billing_mode}": row for row in rows}


async def test_costing_moves_usage_out_of_the_api_spend_group(
    async_session: AsyncSession,
) -> None:
    """A subscription event must not stay behind as API spend in the totals."""
    async_session.add(
        make_v1_event(
            provider="anthropic",
            event_id="anthropic:req_1",
            model="claude-sonnet-4-5",
            machine="laptop",
            ts=_NOW,
            input_tokens=1000,
        )
    )
    imported = models.DailyRollup(
        day=_NOW.date(), provider="anthropic", model="claude-sonnet-4-5", machine="laptop",
        project="", source="", environment="", billing_mode="api_billed",
        provenance="imported", input_tokens=7, total_tokens=7,
    )
    async_session.add(imported)
    await async_session.commit()
    # What ingest does before the event is costed.
    await refresh_rollups_for_days(async_session, "sqlite", [_NOW.date()])
    await async_session.commit()
    assert set(await _rollups(async_session)) == {"derived:api_billed", "imported:api_billed"}

    await sweep_uncosted_costs(
        async_session, billing_mode_overrides={"laptop": "subscription"}
    )
    await async_session.commit()
    async_session.expire_all()

    after = await _rollups(async_session)
    assert set(after) == {"derived:subscription", "imported:api_billed"}
    assert after["derived:subscription"].input_tokens == 1000
    assert after["imported:api_billed"].input_tokens == 7


def test_collector_check_against_the_real_server(tmp_path: Path) -> None:
    """The probes of ``tokemetry-collector --check`` mean what they claim."""
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'live.db').as_posix()}",
        api_bootstrap_token="tkm_admin",
    )
    with TestClient(create_app(settings)) as client:

        def minted(*scopes: str) -> str:
            response = client.post(
                "/api/v1/tokens",
                json={"label": "-".join(scopes), "scopes": list(scopes)},
                headers={"Authorization": "Bearer tkm_admin"},
            )
            assert response.is_success, response.text
            return str(response.json()["token"])

        def check(token: str) -> str | None:
            return Uploader("http://testserver", token, client=client).check()

        assert check(minted("ingest:events", "ingest:limits")) is None
        assert "ingest:limits" in str(check(minted("ingest:events")))
        assert "ingest:events" in str(check(minted("query:read")))
        assert "does not know" in str(check("tkm_wrong"))


def test_migrations_leave_the_log_of_the_server_alone(tmp_path: Path) -> None:
    """A failed start must say why: uvicorn reports it on this logger."""
    log = logging.getLogger("uvicorn.error")
    log.disabled = False
    upgrade_to_head(f"sqlite:///{(tmp_path / 'live.db').as_posix()}")
    assert not log.disabled


async def test_a_late_event_does_not_erase_a_purged_day(async_session: AsyncSession) -> None:
    """After retention the rollups are the only record of a day."""
    old = _NOW - timedelta(days=300)

    def rollup(machine: str, tokens: int) -> models.DailyRollup:
        return models.DailyRollup(
            day=old.date(), provider="anthropic", model="claude-sonnet-4-5", machine=machine,
            project=project_group(""), source="", environment="", billing_mode="subscription",
            provenance="derived", input_tokens=tokens, total_tokens=tokens,
        )

    async_session.add_all([rollup("pc", 3000), rollup("desk", 500)])
    for machine in ("desk", "laptop"):
        async_session.add(
            make_v1_event(
                provider="anthropic", event_id=f"late:{machine}", model="claude-sonnet-4-5",
                machine=machine, ts=old, input_tokens=150,
            )
        )
    async_session.add(models.PurgedDay(day=old.date()))
    await async_session.commit()

    # Ingest comes first, when the billing mode is not known yet.
    await refresh_rollups_for_days(async_session, "sqlite", [old.date()])
    modes = {"desk": "subscription", "laptop": "subscription"}
    await sweep_uncosted_costs(async_session, billing_mode_overrides=modes)
    await rebuild_all_rollups(async_session, "sqlite")
    await async_session.commit()

    totals = await async_session.execute(
        sa.select(models.DailyRollup.machine, models.DailyRollup.total_tokens)
    )
    assert sorted((str(m), int(t)) for m, t in totals.all()) == [
        ("desk", 500), ("laptop", 150), ("pc", 3000),
    ]


async def test_costs_are_committed_in_short_transactions(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One writer at a time: a long sweep would keep uploads waiting."""
    monkeypatch.setattr(app_module, "_COST_COMMIT_EVERY", 2)
    limits: list[int] = []

    async def sweep(session: AsyncSession, limit: int, *args: object) -> int:
        limits.append(limit)
        return await sweep_uncosted_costs(session, limit)

    monkeypatch.setattr(app_module, "sweep_uncosted_costs", sweep)
    for n in range(7):
        async_session.add(
            make_v1_event(
                provider="anthropic", event_id=f"e:{n}", model="claude-sonnet-4-5",
                ts=_NOW, input_tokens=1,
            )
        )
    await async_session.commit()
    factory = async_sessionmaker(async_session.bind, expire_on_commit=False)

    assert await app_module.sweep_costs_in_chunks(factory, 5, {}, ()) == 5
    assert await app_module.sweep_costs_in_chunks(factory, 5, {}, ()) == 2
    assert limits == [2, 2, 1, 2, 2]


async def test_an_upload_gets_its_turn_during_a_long_sweep(
    async_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite does not queue writers, so the sweep has to leave gaps."""
    held = 0.3
    chunks = 6

    async def slow_sweep(session: AsyncSession, limit: int, *args: object) -> int:
        await session.execute(sa.text("UPDATE marker SET n = n + 1"))
        await asyncio.sleep(held)
        return limit

    monkeypatch.setattr(app_module, "sweep_uncosted_costs", slow_sweep)
    engine = create_engine(Settings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'w.db'}"))
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await session.execute(sa.text("CREATE TABLE marker (n INTEGER)"))
            await session.execute(sa.text("INSERT INTO marker VALUES (0)"))
            await session.commit()
        sweep = asyncio.create_task(
            app_module.sweep_costs_in_chunks(
                factory, chunks * app_module._COST_COMMIT_EVERY, {}, ()
            )
        )
        await asyncio.sleep(held / 2)
        async with factory() as upload:
            await upload.execute(sa.text("UPDATE marker SET n = n + 100"))
            await upload.commit()
            assert not sweep.done(), "the upload had to wait for the whole sweep"
        await sweep
    finally:
        await engine.dispose()
