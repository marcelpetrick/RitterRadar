# SPDX-License-Identifier: GPL-3.0-or-later
"""Events a source stops listing are withdrawn after a complete crawl."""

from datetime import UTC, date, datetime, timedelta

from sqlmodel import Session, select

import ritterradar.crawler.worker as worker_mod
from ritterradar.crawler.base_adapter import MarketData
from ritterradar.crawler.worker import _naive_utc
from ritterradar.models.crawl_job import CrawlJob
from ritterradar.models.market import Market
from tests.crawler.test_worker_process import _make_job, _new_job, _StubAdapter, _worker


def _event(name: str, day: int) -> MarketData:
    return MarketData(
        name=name,
        start_date=date(2031, 6, day),
        end_date=date(2031, 6, day + 1),
        source_url=f"https://example.com/{name.replace(' ', '-')}",
        latitude=50.0,
        longitude=8.0,
    )


def _rows(session: Session, source: str) -> dict[str, Market]:
    session.expire_all()
    return {m.name: m for m in session.exec(select(Market).where(Market.source_name == source))}


def _age(session: Session, source: str, days: int) -> None:
    for market in _rows(session, source).values():
        market.last_seen_at = datetime.now(UTC) - timedelta(days=days)
        session.add(market)
    session.commit()


async def _crawl(session: Session, monkeypatch, source_id: int, name: str, events) -> CrawlJob:
    monkeypatch.setattr(worker_mod, "get_adapter", lambda _: _StubAdapter(list(events)))
    job_id = _new_job(session, source_id, name)
    await _worker()._process(job_id, None)  # type: ignore[arg-type]
    session.expire_all()
    job = session.get(CrawlJob, job_id)
    assert job is not None
    return job


async def test_unlisted_event_is_withdrawn_and_returns_when_listed_again(
    session: Session, monkeypatch, client
):
    name = "Withdrawal source"
    source_id, _ = _make_job(session, name)
    kept, dropped = _event("Withdrawal kept", 1), _event("Withdrawal dropped", 10)
    await _crawl(session, monkeypatch, source_id, name, [kept, dropped])
    rows = _rows(session, name)
    assert rows["Withdrawal kept"].last_seen_at is not None
    assert not rows["Withdrawal dropped"].withdrawn

    # Seen recently by any crawl: not withdrawn yet, even when this crawl skipped it.
    await _crawl(session, monkeypatch, source_id, name, [kept])
    assert not _rows(session, name)["Withdrawal dropped"].withdrawn

    _age(session, name, days=3)
    job = await _crawl(session, monkeypatch, source_id, name, [kept])
    assert job.status == "completed"
    rows = _rows(session, name)
    assert rows["Withdrawal dropped"].withdrawn and not rows["Withdrawal kept"].withdrawn
    listed = {m["name"] for m in client.get("/api/markets?include_hidden=true").json()}
    assert "Withdrawal kept" in listed and "Withdrawal dropped" not in listed

    await _crawl(session, monkeypatch, source_id, name, [kept, dropped])
    assert not _rows(session, name)["Withdrawal dropped"].withdrawn


async def test_crawl_listing_under_half_of_known_events_withdraws_nothing(
    session: Session, monkeypatch, caplog
):
    name = "Withdrawal guard source"
    source_id, _ = _make_job(session, name)
    events = [_event(f"Withdrawal guard {n}", n) for n in (1, 4, 7)]
    await _crawl(session, monkeypatch, source_id, name, events)
    _age(session, name, days=3)

    await _crawl(session, monkeypatch, source_id, name, events[:1])

    assert not any(m.withdrawn for m in _rows(session, name).values())
    assert "nothing withdrawn" in caplog.text


async def test_partial_crawl_withdraws_nothing(session: Session, monkeypatch):
    name = "Withdrawal partial source"
    source_id, _ = _make_job(session, name)
    kept, dropped = _event("Withdrawal partial kept", 2), _event("Withdrawal partial dropped", 12)
    await _crawl(session, monkeypatch, source_id, name, [kept, dropped])
    _age(session, name, days=3)

    job = await _crawl(session, monkeypatch, source_id, name, [kept, {"name": ""}])

    assert job.status == "partial"
    assert not _rows(session, name)["Withdrawal partial dropped"].withdrawn


def test_naive_utc_normalises_aware_and_naive_values():
    naive = datetime(2031, 1, 1, 12, 0)
    assert _naive_utc(naive) is naive
    aware = datetime(2031, 1, 1, 13, 0, tzinfo=UTC) + timedelta(hours=0)
    assert _naive_utc(aware) == datetime(2031, 1, 1, 13, 0)
