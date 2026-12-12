# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
"""Tests for the crawl worker job lifecycle (adapters and geocoder stubbed)."""

import asyncio
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import Session, select

import ritterradar.crawler.worker as worker_mod
from ritterradar.crawler.base_adapter import AbstractCrawlerAdapter, MarketData
from ritterradar.crawler.http_client import PoliteHttpClient
from ritterradar.crawler.worker import CrawlWorker, _build_geo_query, _upsert_market
from ritterradar.geocoding.nominatim import GeoResult
from ritterradar.models.crawl_job import CrawlJob
from ritterradar.models.market import Market
from ritterradar.models.source import Source


class _StubAdapter(AbstractCrawlerAdapter):
    def __init__(self, markets: list[MarketData] | None = None, error: Exception | None = None):
        self.markets = markets or []
        self.error = error

    async def crawl(self, client):  # type: ignore[no-untyped-def]
        if self.error:
            raise self.error
        return self.markets


def _make_job(session: Session, name: str, enabled: bool = True) -> tuple[int, int]:
    source = Source(name=name, base_url="https://example.com", adapter_name="stub", enabled=enabled)
    session.add(source)
    session.commit()
    session.refresh(source)
    assert source.id is not None
    job = CrawlJob(source_id=source.id, source_name=name)
    session.add(job)
    session.commit()
    session.refresh(job)
    assert job.id is not None
    return source.id, job.id


def _new_job(session: Session, source_id: int, name: str) -> int:
    job = CrawlJob(source_id=source_id, source_name=name)
    session.add(job)
    session.commit()
    session.refresh(job)
    assert job.id is not None
    return job.id


def _worker() -> CrawlWorker:
    return CrawlWorker(asyncio.Queue(), worker_id=1)


async def test_missing_job_is_ignored():
    await _worker()._process(987654, None)  # type: ignore[arg-type]


async def test_disabled_source_marks_job_skipped(session: Session):
    _, job_id = _make_job(session, "Worker disabled source", enabled=False)
    await _worker()._process(job_id, None)  # type: ignore[arg-type]
    session.expire_all()
    job = session.get(CrawlJob, job_id)
    assert job is not None
    assert job.status == "skipped"


async def test_unknown_adapter_fails_job(session: Session, monkeypatch):
    def unknown(name: str):
        raise KeyError(name)

    monkeypatch.setattr(worker_mod, "get_adapter", unknown)
    _, job_id = _make_job(session, "Worker unknown adapter")
    await _worker()._process(job_id, None)  # type: ignore[arg-type]
    session.expire_all()
    job = session.get(CrawlJob, job_id)
    assert job is not None
    assert job.status == "failed"
    assert job.error_message == "Unknown adapter: 'stub'"


async def test_adapter_error_fails_job_and_records_source_error(session: Session, monkeypatch):
    monkeypatch.setattr(
        worker_mod, "get_adapter", lambda name: _StubAdapter(error=RuntimeError("site down"))
    )
    source_id, job_id = _make_job(session, "Worker adapter error")
    await _worker()._process(job_id, None)  # type: ignore[arg-type]
    session.expire_all()
    job = session.get(CrawlJob, job_id)
    source = session.get(Source, source_id)
    assert job is not None and source is not None
    assert (job.status, job.error_message) == ("failed", "Adapter failed: RuntimeError")
    assert job.finished_at is not None
    assert source.last_error == "Adapter failed: RuntimeError"
    assert source.last_crawled_at is not None


async def test_invalid_records_and_excluded_events_are_reported_as_partial(
    session: Session, monkeypatch
):
    markets = [
        object(),  # A broken adapter record is rejected before persistence.
        MarketData(
            name="Römerfest Carnuntum",
            start_date=date(2031, 6, 1),
            end_date=date(2031, 6, 2),
            source_url="https://example.com/invalid-event",
        ),
        MarketData(
            name="Reversed dates",
            start_date=date(2031, 7, 2),
            end_date=date(2031, 7, 1),
            source_url="https://example.com/reversed-dates",
        ),
    ]
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: _StubAdapter(markets))
    source_id, job_id = _make_job(session, "Worker partial source")

    await _worker()._process(job_id, None)  # type: ignore[arg-type]

    session.expire_all()
    job = session.get(CrawlJob, job_id)
    source = session.get(Source, source_id)
    assert job is not None and source is not None
    # The broken record makes the crawl partial. A reversed date range is an
    # upstream data error: it is skipped and logged but does not count.
    assert job.status == "partial"
    assert job.events_discovered == 3
    assert job.error_message.startswith("Partial crawl: 1 invalid records")
    assert source.last_error == job.error_message
    assert source.last_success_at is not None
    assert (
        session.exec(select(Market).where(Market.source_name == "Worker partial source")).all()
        == []
    )


async def test_failed_geocode_is_coalesced_across_duplicate_locations(
    session: Session, monkeypatch
):
    markets = [
        MarketData(
            name=f"Unlocated listing {index}",
            start_date=date(2031, 8, index),
            end_date=date(2031, 8, index),
            city="Bremen",
            source_url=f"https://example.com/unlocated-{index}",
        )
        for index in (1, 2)
    ]
    calls: list[str] = []

    async def failed_geocode(query: str, user_agent: str, **kwargs: object) -> None:
        calls.append(query)
        return None

    monkeypatch.setattr(worker_mod, "geocode", failed_geocode)
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: _StubAdapter(markets))
    _, job_id = _make_job(session, "Worker geocode miss")

    await _worker()._process(job_id, None)  # type: ignore[arg-type]

    job = session.get(CrawlJob, job_id)
    assert job is not None and job.status == "completed"
    assert calls == ["Bremen"]
    saved = session.exec(select(Market).where(Market.city == "Bremen")).all()
    assert {market.name for market in saved} == {"Unlocated listing 1", "Unlocated listing 2"}


async def test_record_limit_failure_marks_job_and_source(session: Session, monkeypatch):
    markets = [
        MarketData(
            name="Over-budget event",
            start_date=date(2031, 9, 1),
            end_date=date(2031, 9, 2),
            source_url="https://example.com/over-budget",
        )
    ]
    settings = worker_mod.get_settings()
    monkeypatch.setattr(settings, "max_crawl_records", 0)
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: _StubAdapter(markets))
    source_id, job_id = _make_job(session, "Worker budget source")

    await _worker()._process(job_id, None)  # type: ignore[arg-type]

    session.expire_all()
    job = session.get(CrawlJob, job_id)
    source = session.get(Source, source_id)
    assert job is not None and source is not None
    assert job.status == "failed"
    assert job.error_message == "Processing failed or crawl deadline exceeded"
    assert source.last_error == job.error_message


async def test_process_cancellation_marks_job_before_propagating(session: Session, monkeypatch):
    _, job_id = _make_job(session, "Worker cancelled source")
    worker = _worker()
    entered = asyncio.Event()

    async def blocked_process_job(job_id: int, client: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "_process_job", blocked_process_job)
    task = asyncio.create_task(worker._process(job_id, None))  # type: ignore[arg-type]
    await entered.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("worker cancellation must propagate")

    job = session.get(CrawlJob, job_id)
    assert job is not None and job.status == "failed"
    assert job.error_message == "Interrupted by application shutdown"


async def test_successful_crawl_geocodes_only_what_is_needed(session: Session, monkeypatch):
    markets = [
        MarketData(
            name="Worker pre-geocoded market",
            start_date=date(2031, 5, 1),
            end_date=date(2031, 5, 2),
            postal_code="10115",
            city="Berlin",
            source_url="https://example.com/worker-1",
            latitude=52.53,
            longitude=13.38,
        ),
        MarketData(
            name="Worker geocoded market",
            start_date=date(2031, 5, 8),
            end_date=date(2031, 5, 9),
            postal_code="80331",
            city="München",
            source_url="https://example.com/worker-2",
        ),
        MarketData(
            name="Worker unlocated market",
            start_date=date(2031, 5, 15),
            end_date=date(2031, 5, 15),
            source_url="https://example.com/worker-3",
        ),
    ]
    calls: list[tuple[str, dict[str, object]]] = []

    async def fake_geocode(query: str, user_agent: str, **kwargs: object) -> GeoResult:
        calls.append((query, kwargs))
        return GeoResult(48.137, 11.575, "München", False)

    monkeypatch.setattr(worker_mod, "geocode", fake_geocode)
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: _StubAdapter(markets))
    source_id, job_id = _make_job(session, "Worker success source")

    await _worker()._process(job_id, None)  # type: ignore[arg-type]

    session.expire_all()
    job = session.get(CrawlJob, job_id)
    source = session.get(Source, source_id)
    assert job is not None and source is not None
    assert (job.status, job.events_discovered, job.events_inserted, job.events_updated) == (
        "completed",
        3,
        3,
        0,
    )
    assert source.last_success_at is not None and source.last_error is None
    assert calls == [
        (
            "80331, München",
            {
                "country_code": "DE",
                "postal_code": "80331",
                "city": "München",
                "allow_network": True,
            },
        )
    ]
    geocoded = session.exec(select(Market).where(Market.name == "Worker geocoded market")).one()
    assert (geocoded.latitude, geocoded.longitude) == (48.137, 11.575)

    # A second crawl reuses trusted coordinates instead of geocoding again.
    second_job = _new_job(session, source_id, "Worker success source")
    await _worker()._process(second_job, None)  # type: ignore[arg-type]
    session.expire_all()
    job = session.get(CrawlJob, second_job)
    assert job is not None
    assert (job.events_inserted, job.events_updated) == (0, 3)
    assert len(calls) == 1


async def test_run_loop_survives_job_errors_and_stops_on_sentinel(monkeypatch):
    processed: list[int] = []

    async def fake_process(self: CrawlWorker, job_id: int, client: object) -> None:
        processed.append(job_id)
        if job_id == 2:
            raise RuntimeError("boom")

    monkeypatch.setattr(CrawlWorker, "_process", fake_process)
    queue: asyncio.Queue[int | None] = asyncio.Queue()
    for item in (1, 2, 3, None):
        queue.put_nowait(item)

    worker = CrawlWorker(queue, worker_id=0)
    worker.start()
    await asyncio.wait_for(queue.join(), timeout=5)
    await worker.stop()
    assert processed == [1, 2, 3]


async def test_stop_without_start_and_source_updates_without_id():
    worker = _worker()
    await worker.stop()
    await worker._update_source_error(None, "ignored")
    await worker._update_source_success(None)


def test_build_geo_query_prefers_postal_code_and_city_over_address():
    base = {"name": "Q", "start_date": date(2031, 1, 1), "end_date": date(2031, 1, 1)}
    assert _build_geo_query(MarketData(**base, postal_code="24103", city="Kiel")) == "24103, Kiel"
    assert _build_geo_query(MarketData(**base, address="Burg Rabenstein")) == "Burg Rabenstein"
    assert _build_geo_query(MarketData(**base)) == ""


def test_upsert_enriches_existing_market_from_another_source(session: Session):
    first = MarketData(
        name="Worker enrichment market",
        start_date=date(2031, 7, 1),
        end_date=date(2031, 7, 2),
        city="Kiel",
        source_url="https://example.com/enrich-a",
        original_text="short",
    )
    assert _upsert_market(first, None, None, False, "Source A") == (1, 0)

    richer = MarketData(
        name="Worker enrichment market",
        start_date=date(2031, 7, 1),
        end_date=date(2031, 7, 3),
        city="Kiel",
        postal_code="24103",
        address="Rathausplatz",
        program_text="Musik und Gaukler",
        original_text="a much longer original text",
        source_url="https://example.com/enrich-b",
    )
    assert _upsert_market(richer, 54.32, 10.13, False, "Source B") == (0, 1)

    market = session.exec(select(Market).where(Market.name == "Worker enrichment market")).one()
    session.refresh(market)
    # Another source fills gaps but does not move the owning source's end date.
    assert market.end_date == date(2031, 7, 2)
    assert (market.postal_code, market.address) == ("24103", "Rathausplatz")
    assert market.program_text == "Musik und Gaukler"
    assert market.original_text == "a much longer original text"
    assert (market.latitude, market.longitude) == (54.32, 10.13)


def test_upsert_corrects_default_country_but_never_overrides_a_known_one(session: Session):
    base = {
        "name": "Worker country market",
        "start_date": date(2031, 8, 1),
        "end_date": date(2031, 8, 2),
        "postal_code": "9630",
        "city": "Wattwil",
    }
    _upsert_market(
        MarketData(**base, source_url="https://example.com/country-a"), None, None, True, "A"
    )
    swiss = MarketData(**base, country="CH", source_url="https://example.com/country-a")
    assert _upsert_market(swiss, 47.3, 9.08, False, "A") == (0, 1)

    market = session.exec(select(Market).where(Market.name == "Worker country market")).one()
    session.refresh(market)
    assert market.country == "CH"

    # A later source that falls back to the default must not undo the correction.
    default = MarketData(**base, source_url="https://example.com/country-b")
    _upsert_market(default, 47.3, 9.08, False, "B")
    session.refresh(market)
    assert market.country == "CH"


async def test_run_loop_marks_job_failed_when_cancelled_mid_job(session: Session, monkeypatch):
    _, job_id = _make_job(session, "Worker run cancelled")

    async def cancelled_process(self: CrawlWorker, job_id: int, client: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(CrawlWorker, "_process", cancelled_process)
    queue: asyncio.Queue[int | None] = asyncio.Queue()
    queue.put_nowait(job_id)
    worker = CrawlWorker(queue, worker_id=2)
    worker.start()
    assert worker._task is not None
    with pytest.raises(asyncio.CancelledError):
        await worker._task
    # The job is acknowledged so queue.join() cannot hang on shutdown.
    await asyncio.wait_for(queue.join(), timeout=5)

    session.expire_all()
    job = session.get(CrawlJob, job_id)
    assert job is not None
    assert (job.status, job.error_message) == ("failed", "Interrupted by application shutdown")


class _ScopedAdapter(AbstractCrawlerAdapter):
    BASE_URL = "https://www.adapter.example/termine"

    def __init__(self) -> None:
        self.seen: object = None

    async def crawl(self, client):  # type: ignore[no-untyped-def]
        self.seen = client
        client.failures += 1  # e.g. one listing page answered with an HTTP error
        return []


async def test_polite_client_is_scoped_to_adapter_url_and_failures_mark_partial(
    session: Session, monkeypatch
):
    adapter = _ScopedAdapter()
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: adapter)
    source_id, job_id = _make_job(session, "Worker scoped client")
    raw = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    shared = PoliteHttpClient(raw)

    async with raw:
        await _worker()._process(job_id, shared)

    # The adapter's own URL wins over the source row, and requests are confined to it.
    assert adapter.BASE_URL == "https://www.adapter.example/termine"
    assert isinstance(adapter.seen, PoliteHttpClient) and adapter.seen is not shared
    assert adapter.seen._allowed_hosts == frozenset({"adapter.example", "www.adapter.example"})
    assert shared.failures == 0

    session.expire_all()
    job = session.get(CrawlJob, job_id)
    source = session.get(Source, source_id)
    assert job is not None and source is not None
    assert job.status == "partial"
    assert job.error_message.startswith("Partial crawl: 0 invalid records")
    assert source.last_error == job.error_message and source.last_success_at is not None


async def test_wall_clock_budget_stops_persisting_records(session: Session, monkeypatch):
    markets = [
        MarketData(
            name="Worker slow crawl market",
            start_date=date(2031, 10, 1),
            end_date=date(2031, 10, 2),
            source_url="https://example.com/slow-crawl",
            latitude=50.0,
            longitude=8.0,
        )
    ]
    ticks = iter([0.0])
    monkeypatch.setattr(
        worker_mod, "time", SimpleNamespace(monotonic=lambda: next(ticks, float("inf")))
    )
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: _StubAdapter(markets))
    source_id, job_id = _make_job(session, "Worker slow crawl")

    await _worker()._process(job_id, None)  # type: ignore[arg-type]

    session.expire_all()
    job = session.get(CrawlJob, job_id)
    source = session.get(Source, source_id)
    assert job is not None and source is not None
    assert (job.status, job.error_message) == (
        "failed",
        "Processing failed or crawl deadline exceeded",
    )
    assert source.last_error == job.error_message
    assert session.exec(select(Market).where(Market.name == "Worker slow crawl market")).all() == []


async def test_bookkeeping_tolerates_rows_deleted_during_crawl(session: Session):
    worker = _worker()
    await worker._fail(987001, "gone")
    await worker._complete(987001, 1, 1, 0)
    await worker._update_source_error(987002, "gone")
    await worker._update_source_success(987002)
    assert session.get(CrawlJob, 987001) is None
    assert session.get(Source, 987002) is None


def test_upsert_insert_race_is_counted_as_no_change(session: Session, monkeypatch):
    market = MarketData(
        name="Worker race market",
        start_date=date(2031, 11, 1),
        end_date=date(2031, 11, 2),
        source_url="https://example.com/race",
    )
    assert _upsert_market(market, None, None, False, "Race") == (1, 0)

    # Another worker inserted the same identity between lookup and insert.
    monkeypatch.setattr(worker_mod, "_find_existing_market", lambda *args, **kwargs: None)
    assert _upsert_market(market, 50.0, 8.0, False, "Race") == (0, 0)

    rows = session.exec(select(Market).where(Market.name == "Worker race market")).all()
    assert len(rows) == 1
    assert rows[0].latitude is None


async def test_geocoding_budget_stores_remaining_events_without_lookups(
    session: Session, monkeypatch
):
    markets = [
        MarketData(
            name="Worker deferred geocode market",
            start_date=date(2031, 12, 1),
            end_date=date(2031, 12, 2),
            postal_code="99084",
            city="Erfurt",
            source_url="https://example.com/deferred-geocode",
        )
    ]
    calls: list[object] = []

    async def cache_miss(query: str, user_agent: str, **kwargs: object) -> None:
        calls.append(kwargs["allow_network"])

    # The job starts at t=0; the record is reached after the geocoding window
    # (the last quarter of the 900 s budget) but before the job deadline.
    ticks = iter([0.0])
    monkeypatch.setattr(worker_mod, "time", SimpleNamespace(monotonic=lambda: next(ticks, 700.0)))
    monkeypatch.setattr(worker_mod, "geocode", cache_miss)
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: _StubAdapter(markets * 2))
    source_id, job_id = _make_job(session, "Worker deferred geocode")

    await _worker()._process(job_id, None)  # type: ignore[arg-type]

    session.expire_all()
    job = session.get(CrawlJob, job_id)
    source = session.get(Source, source_id)
    assert job is not None and source is not None
    assert (job.status, job.events_inserted) == ("completed", 1)
    assert source.last_success_at is not None and source.last_error is None
    # Unresolved cache-only results are retried per record, never over the network.
    assert calls == [False, False]
    query = select(Market).where(Market.name == "Worker deferred geocode market")
    stored = session.exec(query).one()
    assert stored.latitude is None
