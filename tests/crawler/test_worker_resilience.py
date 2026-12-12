# SPDX-License-Identifier: GPL-3.0-or-later
"""Crawl worker recovery when bookkeeping or the database fails."""

import asyncio
import threading
from datetime import date

import httpx
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

import ritterradar.crawler.base_adapter as base_adapter_mod
import ritterradar.crawler.worker as worker_mod
from ritterradar.crawler.base_adapter import AbstractCrawlerAdapter, MarketData, validate_market
from ritterradar.crawler.worker import CrawlWorker, _upsert_market
from ritterradar.models.crawl_job import CrawlJob
from ritterradar.models.market import Market
from ritterradar.models.source import Source


def _locked_engine():
    raise OperationalError("UPDATE crawl_job", {}, Exception("database is locked"))


def _make_job(session: Session, name: str, status: str = "pending") -> tuple[int, int]:
    source = Source(name=name, base_url="https://example.com", adapter_name="stub")
    session.add(source)
    session.commit()
    session.refresh(source)
    assert source.id is not None
    job = CrawlJob(source_id=source.id, source_name=name, status=status)
    session.add(job)
    session.commit()
    session.refresh(job)
    assert job.id is not None
    return source.id, job.id


def _offline_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))


async def test_locked_database_during_failure_bookkeeping_keeps_the_worker_alive(monkeypatch):
    processed: list[int] = []

    async def broken_process(self: CrawlWorker, job_id: int, client: object) -> None:
        processed.append(job_id)
        raise RuntimeError("adapter bug")

    monkeypatch.setattr(CrawlWorker, "_process", broken_process)
    monkeypatch.setattr(worker_mod, "make_client", _offline_client)
    monkeypatch.setattr(worker_mod, "get_engine", _locked_engine)
    queue: asyncio.Queue[int | None] = asyncio.Queue()
    for item in (101, 102, None):
        queue.put_nowait(item)

    worker = CrawlWorker(queue, worker_id=7)
    worker.start()
    assert worker._task is not None
    await asyncio.wait_for(worker._task, timeout=5)

    # Both jobs were taken although recording their failure raised every time.
    assert processed == [101, 102]
    assert worker.restarts == 0
    await asyncio.wait_for(queue.join(), timeout=5)


async def test_failure_paths_inside_process_are_best_effort(session: Session, monkeypatch):
    async def deadline(self: CrawlWorker, job_id: int, client: object) -> None:
        raise TimeoutError

    monkeypatch.setattr(CrawlWorker, "_process_job", deadline)
    monkeypatch.setattr(worker_mod, "get_engine", _locked_engine)
    worker = CrawlWorker(asyncio.Queue(), worker_id=8)

    # Neither the failed job update nor the source lookup may raise.
    await worker._process(1, None)  # type: ignore[arg-type]
    await worker._update_source_error(1, "still locked")
    await worker._update_source_success(1)


async def test_dead_worker_is_restarted_but_not_after_stop(monkeypatch):
    attempts = 0

    def flaky_client() -> httpx.AsyncClient:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("client setup failed")
        return _offline_client()

    monkeypatch.setattr(worker_mod, "make_client", flaky_client)
    monkeypatch.setattr(worker_mod, "_RESTART_DELAY", 0.001)
    queue: asyncio.Queue[int | None] = asyncio.Queue()
    worker = CrawlWorker(queue, worker_id=9)
    worker.start()
    first = worker._task
    for _ in range(100):
        if worker.restarts:
            break
        await asyncio.sleep(0.01)
    assert worker.restarts == 1 and worker._task is not first

    # A sentinel ends the replacement normally; that is not restarted.
    queue.put_nowait(None)
    assert worker._task is not None
    await asyncio.wait_for(worker._task, timeout=5)
    await asyncio.sleep(0)
    assert worker.restarts == 1 and attempts == 2

    # Stopping a worker never spawns a replacement, even if it then fails.
    monkeypatch.setattr(worker_mod, "make_client", lambda: (_ for _ in ()).throw(RuntimeError))
    worker.start()
    await worker.stop()
    await asyncio.sleep(0.01)
    assert worker.restarts == 1


async def test_job_no_longer_pending_is_not_crawled_again(session: Session, monkeypatch):
    def unexpected(name: str):
        raise AssertionError("a stale-reset job must not be crawled")

    monkeypatch.setattr(worker_mod, "get_adapter", unexpected)
    _, job_id = _make_job(session, "Worker reset job", status="failed")

    await CrawlWorker(asyncio.Queue(), worker_id=1)._process(job_id, None)  # type: ignore[arg-type]

    session.expire_all()
    job = session.get(CrawlJob, job_id)
    assert job is not None and job.status == "failed"


class _Adapter(AbstractCrawlerAdapter):
    def __init__(self, markets: list[MarketData]) -> None:
        self.markets = markets

    async def crawl(self, client):  # type: ignore[no-untyped-def]
        return self.markets


async def test_record_database_work_runs_off_the_event_loop(session: Session, monkeypatch):
    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}
    real_upsert, real_trusted = worker_mod._upsert_market, worker_mod._get_trusted_coordinates

    def upsert(*args):  # type: ignore[no-untyped-def]
        threads["upsert"] = threading.get_ident()
        return real_upsert(*args)

    def trusted(mdata):  # type: ignore[no-untyped-def]
        threads["trusted"] = threading.get_ident()
        return real_trusted(mdata)

    market = MarketData(
        name="Worker threaded market",
        start_date=date(2031, 11, 1),
        end_date=date(2031, 11, 2),
        source_url="https://example.com/threaded",
    )
    monkeypatch.setattr(worker_mod, "_upsert_market", upsert)
    monkeypatch.setattr(worker_mod, "_get_trusted_coordinates", trusted)
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: _Adapter([market]))
    _, job_id = _make_job(session, "Worker threaded source")

    await CrawlWorker(asyncio.Queue(), worker_id=1)._process(job_id, None)  # type: ignore[arg-type]

    assert set(threads) == {"upsert", "trusted"}
    assert loop_thread not in threads.values()
    session.expire_all()
    job = session.get(CrawlJob, job_id)
    assert job is not None and (job.status, job.events_inserted) == ("completed", 1)


def test_validation_reuses_one_type_adapter(monkeypatch):
    def rebuilt(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("TypeAdapter must not be built per record")

    monkeypatch.setattr(base_adapter_mod, "TypeAdapter", rebuilt)
    market = MarketData(
        name="Validated once",
        start_date=date(2031, 1, 1),
        end_date=date(2031, 1, 1),
        source_url="https://example.com/validated",
    )
    assert validate_market(market) == market


def test_other_source_neither_moves_end_date_nor_replaces_program(session: Session):
    owner = MarketData(
        name="Worker owned dates market",
        start_date=date(2031, 9, 5),
        end_date=date(2031, 9, 6),
        city="Lübeck",
        program_text="Ritterturnier",
        source_url="https://example.com/owned-a",
    )
    assert _upsert_market(owner, None, None, False, "Owner") == (1, 0)
    other = MarketData(
        name="Worker owned dates market",
        start_date=date(2031, 9, 5),
        end_date=date(2031, 9, 7),
        city="Lübeck",
        program_text="Gaukler",
        source_url="https://example.com/owned-b",
    )

    # Alternating crawls of both sources leave the row stable.
    for _ in range(2):
        assert _upsert_market(other, None, None, False, "Other") == (0, 1)
        assert _upsert_market(owner, None, None, False, "Owner") == (0, 1)
        market = session.exec(
            select(Market).where(Market.name == "Worker owned dates market")
        ).one()
        session.refresh(market)
        assert (market.end_date, market.program_text) == (date(2031, 9, 6), "Ritterturnier")

    # The owning source may still correct its own values.
    corrected = MarketData(
        **{**owner.__dict__, "end_date": date(2031, 9, 8), "program_text": "Ritterturnier+"}
    )
    assert _upsert_market(corrected, None, None, False, "Owner") == (0, 1)
    session.refresh(market)
    assert (market.end_date, market.program_text) == (date(2031, 9, 8), "Ritterturnier+")
