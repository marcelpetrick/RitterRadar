# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""FastAPI dependency for database sessions."""

import logging
from collections.abc import Generator
from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from ritterradar.database.engine import get_engine

logger = logging.getLogger(__name__)


def get_session() -> Generator[Session, None, None]:
    """Yield a SQLModel session; uncommitted work is rolled back on close.

    Handlers that write call :func:`commit` before returning, so a failed
    write becomes an error response instead of a success the browser has
    already received.
    """
    with Session(get_engine()) as session:
        yield session


# scope="function" closes the session before the response is sent.
SessionDep = Annotated[Session, Depends(get_session, scope="function")]


def commit(session: Session) -> None:
    """Commit or report a busy/unavailable database as HTTP 503."""
    try:
        session.commit()
    except OperationalError as exc:
        session.rollback()
        # The statement parameters can contain the home location: log the
        # driver's reason only.
        logger.warning("Database write failed: %s", exc.orig)
        raise HTTPException(503, "Database unavailable; retry later") from None
