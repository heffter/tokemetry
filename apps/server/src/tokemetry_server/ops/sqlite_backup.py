"""Consistent copies of a SQLite database, taken while the server runs.

Copying ``tokemetry.db`` by hand is not safe: recent rows live in the ``-wal``
file next to it, and a copy taken during a write can be torn. SQLite's online
backup API gives one consistent file. It is used for the scheduled backups of a
single-container deployment (:func:`run_due_backup`) and for moving a database
to another host (``python -m tokemetry_server backup --to FILE``).
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlalchemy as sa

#: Scheduled backups are named ``tokemetry-<UTC stamp>.db``.
_PREFIX = "tokemetry-"
_SUFFIX = ".db"
_STAMP = "%Y%m%dT%H%M%SZ"


class BackupError(RuntimeError):
    """The backup could not be taken; no file was published."""


def sqlite_path(database_url: str) -> Path | None:
    """The file behind a SQLite URL, or None for another or in-memory database."""
    url = sa.make_url(database_url)
    if url.get_backend_name() != "sqlite" or url.database in (None, "", ":memory:"):
        return None
    return Path(str(url.database))


def backup_database(source: Path, target: Path) -> None:
    """Copy the database at ``source`` to the single file ``target``.

    The copy is checked before it gets its final name, so a file under that name
    is always complete.

    Raises:
        BackupError: If the source is missing, the target exists, or the copy
            fails its integrity check.
    """
    if not source.is_file():
        raise BackupError(f"no database at {source}")
    if target.exists():
        raise BackupError(f"{target} already exists; not overwriting it")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(partial)) as dst:
            src.backup(dst)
            # Leave write-ahead logging, so the copy is one file with no sidecars.
            dst.execute("PRAGMA journal_mode=DELETE")
            result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise BackupError(f"the copy of {source} failed its integrity check: {result}")
        partial.rename(target)
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"backup of {source} failed: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)


def _existing(directory: Path) -> list[tuple[datetime, Path]]:
    """Scheduled backups in ``directory``, oldest first; other files are ignored."""
    found: list[tuple[datetime, Path]] = []
    for path in directory.glob(f"{_PREFIX}*{_SUFFIX}"):
        stamp = path.name[len(_PREFIX) : -len(_SUFFIX)]
        try:
            found.append((datetime.strptime(stamp, _STAMP).replace(tzinfo=UTC), path))
        except ValueError:
            continue
    return sorted(found)


def run_due_backup(
    source: Path, directory: Path, interval: timedelta, keep: int, now: datetime
) -> Path | None:
    """Take a backup if the newest one is older than ``interval``.

    Judging by the files and not by a timer keeps the schedule across restarts.
    Old backups are pruned only after a new one succeeded.

    Returns:
        The new backup, or None when none was due.
    """
    existing = _existing(directory)
    if existing and now - existing[-1][0] < interval:
        return None
    # Left behind when the server was ended in the middle of a copy.
    for leftover in directory.glob(f"{_PREFIX}*{_SUFFIX}.partial*"):
        leftover.unlink()
    target = directory / f"{_PREFIX}{now.strftime(_STAMP)}{_SUFFIX}"
    backup_database(source, target)
    for _, path in _existing(directory)[:-keep]:
        path.unlink()
    return target
