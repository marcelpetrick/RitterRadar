# SPDX-License-Identifier: GPL-3.0-or-later
"""Schema migration at startup and SQLite connection settings."""

from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlmodel import Session, SQLModel, select

import ritterradar.database.migrations as migrations
import ritterradar.models  # noqa: F401 — register all models
from ritterradar.config import Settings
from ritterradar.database.engine import BUSY_TIMEOUT_MS, create_sqlite_engine
from ritterradar.models.market import Market


@pytest.fixture
def file_engine(tmp_path):
    engine = create_sqlite_engine(tmp_path / "data" / "ritterradar.db")
    yield engine
    engine.dispose()


def _scripts(engine) -> ScriptDirectory:
    return ScriptDirectory.from_config(
        migrations.alembic_config(migrations.find_alembic_ini(), engine)
    )


def _head(engine) -> str:
    head = _scripts(engine).get_current_head()
    assert head is not None
    return head


def _revision(engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def _schema_drift(engine) -> list:
    with engine.connect() as connection:
        return compare_metadata(MigrationContext.configure(connection), SQLModel.metadata)


def test_file_database_uses_wal_busy_timeout_and_normal_sync(file_engine):
    with file_engine.connect() as connection:
        assert connection.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert connection.execute(text("PRAGMA busy_timeout")).scalar() == BUSY_TIMEOUT_MS
        assert connection.execute(text("PRAGMA synchronous")).scalar() == 1  # NORMAL


def test_fresh_database_is_created_by_migrations(file_engine):
    migrations.upgrade_database(file_engine, migrations.find_alembic_ini())

    assert _revision(file_engine) == _head(file_engine)
    assert _schema_drift(file_engine) == []


def test_legacy_create_all_database_is_stamped_and_keeps_data(file_engine):
    # Releases before startup migrations created the initial schema with
    # create_all and recorded no revision.
    from alembic import command

    command.upgrade(
        migrations.alembic_config(migrations.find_alembic_ini(), file_engine), "12c0a110fad2"
    )
    with file_engine.begin() as conn:
        conn.execute(text("DROP TABLE alembic_version"))
        conn.execute(
            text(
                "INSERT INTO market (name, market_type, start_date, end_date, country,"
                " geocode_uncertain, original_text, source_url, source_name, hidden,"
                " confidence_score, created_at, updated_at) VALUES ('Legacy', 'medieval',"
                " '2030-05-01', '2030-05-02', 'DE', 0, '', 'https://example.com/legacy',"
                " 'Test', 0, 1.0, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
    assert "alembic_version" not in inspect(file_engine).get_table_names()

    migrations.upgrade_database(file_engine, migrations.find_alembic_ini())

    assert _revision(file_engine) == _head(file_engine)
    with Session(file_engine) as session:
        assert [m.name for m in session.exec(select(Market)).all()] == ["Legacy"]


def test_current_schema_without_revision_upgrades_cleanly(file_engine):
    SQLModel.metadata.create_all(file_engine)

    migrations.upgrade_database(file_engine, migrations.find_alembic_ini())

    assert _revision(file_engine) == _head(file_engine)


def test_migrated_database_upgrade_is_idempotent(file_engine):
    ini = migrations.find_alembic_ini()
    migrations.upgrade_database(file_engine, ini)
    migrations.upgrade_database(file_engine, ini)

    assert _revision(file_engine) == _head(file_engine)


def test_baseline_revision_is_the_initial_schema(file_engine):
    revision = _scripts(file_engine).get_revision(migrations.BASELINE_REVISION)
    assert revision is not None and revision.down_revision is None


def test_prepare_schema_migrates_configured_file_database(tmp_path, monkeypatch, file_engine):
    monkeypatch.setattr(
        migrations, "get_settings", lambda: Settings(_env_file=None, db_path=tmp_path / "x.db")
    )
    monkeypatch.setattr(migrations, "get_engine", lambda: file_engine)

    migrations.prepare_schema()

    assert _revision(file_engine) == _head(file_engine)


def test_prepare_schema_keeps_create_all_for_in_memory_database(monkeypatch):
    engine = create_sqlite_engine(Path(":memory:"))
    monkeypatch.setattr(
        migrations, "get_settings", lambda: Settings(_env_file=None, db_path=":memory:")
    )
    monkeypatch.setattr(migrations, "get_engine", lambda: engine)
    try:
        migrations.prepare_schema()
        tables = set(inspect(engine).get_table_names())
        assert "market" in tables
        assert "alembic_version" not in tables
    finally:
        engine.dispose()


def test_alembic_files_are_found_from_working_directory(tmp_path):
    (tmp_path / "alembic").mkdir()
    (tmp_path / "alembic" / "env.py").write_text("", encoding="utf-8")
    (tmp_path / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    assert migrations.find_alembic_ini([elsewhere, tmp_path]) == tmp_path / "alembic.ini"


def test_missing_alembic_files_give_clear_error(tmp_path):
    with pytest.raises(migrations.MigrationsNotFoundError, match="alembic.ini"):
        migrations.find_alembic_ini([tmp_path])
