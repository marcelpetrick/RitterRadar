# SPDX-License-Identifier: GPL-3.0-or-later
"""Market filters run in SQL; the storage cap applies to the filtered rows."""

from datetime import UTC, date, datetime

from fastapi.testclient import TestClient
from sqlmodel import Session

import ritterradar.api.markets as markets_api
from tests.api.test_markets import _make_market

URL = "https://www.taterman.at/termin/sql-filter-regression/"


def test_cap_counts_only_rows_matching_the_filters(
    client: TestClient, session: Session, monkeypatch
):
    for day in (1, 2, 3):
        _make_market(
            session,
            name=f"Cap {day}",
            source_url=f"https://example.com/cap-{day}",
            start_date=date(2042, 1, day),
            end_date=date(2042, 1, day),
        )
    monkeypatch.setattr(markets_api, "_CAP", 3)

    month = client.get("/api/markets?date_from=2042-01-01&date_to=2042-01-31")
    assert month.status_code == 200
    assert [row["name"] for row in month.json()] == ["Cap 1", "Cap 2", "Cap 3"]
    assert client.get("/api/markets?include_hidden=true").status_code == 503


def test_type_and_hidden_filters_still_apply(client: TestClient, session: Session):
    window = "date_from=2043-02-01&date_to=2043-02-28"
    _make_market(
        session,
        name="Viking visible",
        market_type="viking",
        source_url="https://example.com/vik-visible",
        start_date=date(2043, 2, 1),
        end_date=date(2043, 2, 2),
    )
    _make_market(
        session,
        name="Viking hidden",
        market_type="viking",
        hidden=True,
        source_url="https://example.com/vik-hidden",
        start_date=date(2043, 2, 3),
        end_date=date(2043, 2, 4),
    )
    _make_market(
        session,
        name="Medieval",
        source_url="https://example.com/med-feb",
        start_date=date(2043, 2, 5),
        end_date=date(2043, 2, 6),
    )
    names = [r["name"] for r in client.get(f"/api/markets?{window}&market_type=viking").json()]
    assert names == ["Viking visible"]
    names = [
        r["name"]
        for r in client.get(f"/api/markets?{window}&market_type=viking&include_hidden=true").json()
    ]
    assert names == ["Viking visible", "Viking hidden"]


def test_hidden_newer_correction_still_supersedes_old_dates(client: TestClient, session: Session):
    """The suppressing row is outside the SQL filter (hidden) but must be considered."""
    for start, end, updated, hidden in [
        (date(2044, 9, 26), date(2044, 9, 27), 1, False),
        (date(2044, 9, 25), date(2044, 9, 27), 2, True),
    ]:
        _make_market(
            session,
            name="Hidden correction",
            source_name="Taterman.at",
            source_url=URL,
            start_date=start,
            end_date=end,
            hidden=hidden,
            updated_at=datetime(2044, 9, updated, tzinfo=UTC),
        )
    window = "date_from=2044-09-01&date_to=2044-09-30"
    assert client.get(f"/api/markets?{window}").json() == []
    rows = client.get(f"/api/markets?{window}&include_hidden=true").json()
    assert [row["start_date"] for row in rows] == ["2044-09-25"]
