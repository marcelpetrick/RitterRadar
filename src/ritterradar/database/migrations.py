# SPDX-License-Identifier: GPL-3.0-or-later
"""Bring the database schema to the current Alembic revision at startup.

Alembic is the only schema mechanism for file databases. Databases created by
releases that used ``SQLModel.metadata.create_all`` have the tables but no
``alembic_version``; they are stamped with the baseline revision (the schema
create_all produced) and then upgraded like any other database.
"""

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.engine import Engine
from sqlmodel import SQLModel

from ritterradar.config import get_settings
from ritterradar.database.engine import get_engine

logger = logging.getLogger(__name__)

# The initial revision equals the schema that create_all produced before
# startup migrations existed; legacy databases are stamped with it.
BASELINE_REVISION = "12c0a110fad2"
_APP_TABLES = {"market", "source", "crawl_job", "user_settings", "geocoding_cache"}


class MigrationsNotFoundError(RuntimeError):
    """alembic.ini and its script directory are not available."""


def find_alembic_ini(candidates: list[Path] | None = None) -> Path:
    """Locate alembic.ini beside the working directory or the source checkout.

    The container image ships it in /app (the working directory); a source
    checkout keeps it at the repository root above ``src/``.
    """
    if candidates is None:
        candidates = [Path.cwd(), Path(__file__).resolve().parents[3]]
    for directory in candidates:
        ini = directory / "alembic.ini"
        if ini.is_file() and (directory / "alembic" / "env.py").is_file():
            return ini
    raise MigrationsNotFoundError(
        "Database migrations not found: start RitterRadar from the directory that "
        "contains alembic.ini and alembic/ (the project root, or /app in the image)"
    )


def alembic_config(ini: Path, engine: Engine) -> Config:
    """Return an Alembic config that reuses ``engine`` and the app's logging."""
    config = Config(str(ini))
    config.set_main_option("script_location", str(ini.parent / "alembic"))
    config.attributes["engine"] = engine
    return config


def upgrade_database(engine: Engine, ini: Path) -> None:
    """Stamp a legacy create_all database if needed, then upgrade to head."""
    config = alembic_config(ini, engine)
    tables = set(inspect(engine).get_table_names())
    if "alembic_version" not in tables and tables & _APP_TABLES:
        logger.info("Stamping existing database without migration history")
        command.stamp(config, BASELINE_REVISION)
    command.upgrade(config, "head")


def prepare_schema() -> None:
    """Create or migrate the schema for the configured database."""
    import ritterradar.models  # noqa: F401 — side-effect: registers all models

    engine = get_engine()
    if str(get_settings().db_path) == ":memory:":
        # A private in-memory database (tests) disappears with the process.
        SQLModel.metadata.create_all(engine)
        return
    upgrade_database(engine, find_alembic_ini())
