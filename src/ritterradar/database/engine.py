# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""SQLite engine creation."""

from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import create_engine

from ritterradar.config import get_settings

# Populated on first call to get_engine()
_engine: Engine | None = None

BUSY_TIMEOUT_MS = 5000


def _configure_sqlite(dbapi_connection: Any, _record: Any) -> None:
    """Let the crawler and API write concurrently without "database is locked".

    WAL lets readers proceed during a write; busy_timeout makes a writer wait
    for the lock instead of failing at once. NORMAL is durable under WAL except
    for the last transactions on power loss, which a re-crawl restores.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def create_sqlite_engine(db_path: Path) -> Engine:
    """Create an engine for a SQLite file with WAL and a busy timeout."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path}",
        echo=False,
        connect_args={"check_same_thread": False},
    )
    event.listen(engine, "connect", _configure_sqlite)
    return engine


def get_engine() -> Engine:
    """Return the (singleton) SQLAlchemy engine, creating it on first call."""
    global _engine
    if _engine is None:
        _engine = create_sqlite_engine(Path(get_settings().db_path))
    return _engine
