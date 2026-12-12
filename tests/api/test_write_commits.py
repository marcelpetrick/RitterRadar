# SPDX-License-Identifier: GPL-3.0-or-later
"""Writes are committed before the response, so failures reach the client."""

from contextlib import contextmanager
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from ritterradar.models.geocoding_cache import GeocodingCache
from ritterradar.models.market import Market
from tests.api.test_markets import _make_market


@pytest.fixture
def database_locked(monkeypatch):
    """Context in which every commit fails as SQLite does under a held write lock."""

    def locked(_self):
        raise OperationalError("COMMIT", ("home-secret",), Exception("database is locked"))

    @contextmanager
    def active():
        with monkeypatch.context() as patch:
            patch.setattr(Session, "commit", locked)
            yield

    return active


def test_hide_reports_failed_commit_and_keeps_state(
    client: TestClient, session: Session, test_engine, database_locked, caplog
):
    market = _make_market(session, name="Locked hide", source_url="https://example.com/locked")
    with database_locked():
        response = client.post(f"/api/markets/{market.id}/hide")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable; retry later"}
    with Session(test_engine) as fresh:
        assert fresh.get(Market, market.id).hidden is False
    assert "database is locked" in caplog.text
    assert "home-secret" not in caplog.text


def test_settings_update_reports_failed_commit(client: TestClient, database_locked):
    before = client.get("/api/settings").json()["default_radius_km"]
    with database_locked():
        response = client.put("/api/settings", json={"default_radius_km": before + 1})

    assert response.status_code == 503
    assert response.json()["detail"] == "Database unavailable; retry later"
    assert client.get("/api/settings").json()["default_radius_km"] == before


def test_clear_history_reports_failed_commit(
    client: TestClient, session: Session, test_engine, database_locked
):
    session.add(
        GeocodingCache(query="locked-history", latitude=1.0, longitude=2.0, display_name="x")
    )
    session.commit()
    with database_locked():
        response = client.delete("/api/settings/history")

    assert response.status_code == 503
    with Session(test_engine) as fresh:
        rows = fresh.exec(select(GeocodingCache).where(GeocodingCache.query == "locked-history"))
        assert len(rows.all()) == 1


def test_successful_write_is_visible_to_the_next_request(client: TestClient, session: Session):
    market = _make_market(
        session,
        name="Immediate",
        source_url="https://example.com/immediate",
        start_date=date(2041, 3, 1),
        end_date=date(2041, 3, 2),
    )
    assert client.post(f"/api/markets/{market.id}/hide").json()["hidden"] is True
    assert client.get("/api/markets?date_from=2041-03-01&date_to=2041-03-31").json() == []
