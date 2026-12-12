# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Crawler worker — processes one CrawlJob at a time with full failure isolation."""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, func, select

from ritterradar.config import get_settings
from ritterradar.crawler.base_adapter import MarketData, validate_market
from ritterradar.crawler.http_client import PoliteHttpClient, make_client
from ritterradar.crawler.registry import get_adapter
from ritterradar.database.engine import get_engine
from ritterradar.event_scope import exclusion_reason
from ritterradar.geocoding.nominatim import GeoResult, geocode
from ritterradar.market_identity import has_stable_event_url
from ritterradar.models.crawl_job import CrawlJob
from ritterradar.models.market import Market
from ritterradar.models.source import Source

logger = logging.getLogger(__name__)
# Pause before replacing a dead worker so a persistent fault cannot spin.
_RESTART_DELAY = 1.0


class CrawlWorker:
    """Pulls jobs from an asyncio.Queue and processes them one by one."""

    def __init__(self, queue: "asyncio.Queue[int | None]", worker_id: int) -> None:
        self._queue = queue
        self._worker_id = worker_id
        self._task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._stopping = False
        self.restarts = 0

    def start(self) -> None:
        self._stopping = False
        self._spawn(0.0)

    def _spawn(self, delay: float) -> None:
        self._task = asyncio.create_task(self._run(delay), name=f"crawler-worker-{self._worker_id}")
        self._task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: "asyncio.Task[None]") -> None:
        """Replace a worker that died unexpectedly; shutdown and sentinels end it."""
        if self._stopping or task.cancelled() or task.exception() is None:
            return
        logger.error(
            "Worker %d stopped unexpectedly (%s); restarting",
            self._worker_id,
            type(task.exception()).__name__,
        )
        self.restarts += 1
        self._spawn(_RESTART_DELAY)

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    async def _run(self, delay: float = 0.0) -> None:
        if delay:
            await asyncio.sleep(delay)
        async with make_client() as http:
            client = PoliteHttpClient(http)
            while True:
                job_id = await self._queue.get()
                if job_id is None:
                    self._queue.task_done()
                    break
                try:
                    await self._process(job_id, client)
                except asyncio.CancelledError:
                    await self._fail(job_id, "Interrupted by application shutdown")
                    raise
                except Exception as exc:
                    # Never let one job end the loop: a dead worker would leave
                    # the queue undrained and the job stuck as running.
                    logger.error(
                        "Worker %d: unhandled error for job %d (%s)",
                        self._worker_id,
                        job_id,
                        type(exc).__name__,
                    )
                    await self._fail(
                        job_id, "Unexpected processing failure; inspect local diagnostics"
                    )
                finally:
                    self._queue.task_done()

    async def _process(self, job_id: int, client: PoliteHttpClient) -> None:
        try:
            async with asyncio.timeout(get_settings().crawl_timeout_seconds):
                await self._process_job(job_id, client)
        except asyncio.CancelledError:
            await self._fail(job_id, "Interrupted by application shutdown")
            raise
        except Exception:
            message = "Processing failed or crawl deadline exceeded"
            await self._fail(job_id, message)
            await self._update_source_error(_job_source_id(job_id), message)

    async def _process_job(self, job_id: int, client: PoliteHttpClient) -> None:
        settings = get_settings()
        # The budget covers the whole job, matching the asyncio.timeout in _process.
        deadline = time.monotonic() + settings.crawl_timeout_seconds
        # Nominatim allows about one lookup per second, so a first crawl of a large
        # source cannot geocode every location in time. Stop new lookups early
        # enough to store every event; the next crawl resolves the rest.
        geocode_until = deadline - min(300.0, settings.crawl_timeout_seconds / 4)
        source_name: str = ""
        source_adapter: str = ""
        source_id: int | None = None
        source_url = ""

        with Session(get_engine()) as session:
            job = session.get(CrawlJob, job_id)
            if job is None:
                logger.error("Worker %d: job %d not found in DB", self._worker_id, job_id)
                return
            if job.status != "pending":
                # e.g. reset as stale by the queue and enqueued again meanwhile
                logger.warning(
                    "Worker %d: job %d is %s; not processing", self._worker_id, job_id, job.status
                )
                return

            source = session.get(Source, job.source_id)
            if source is None or not source.enabled:
                job.status = "skipped"
                session.add(job)
                session.commit()
                return

            # Read all attributes we need before session closes
            source_name = job.source_name
            source_adapter = source.adapter_name
            source_id = source.id
            source_url = source.base_url

            job.status = "running"
            job.started_at = datetime.now(UTC)
            session.add(job)
            session.commit()

        logger.info("Worker %d: crawling %s", self._worker_id, source_name)
        try:
            adapter = get_adapter(source_adapter)
        except KeyError:
            await self._fail(job_id, f"Unknown adapter: {source_adapter!r}")
            return

        if not adapter.BASE_URL:
            adapter.BASE_URL = source_url
        if isinstance(client, PoliteHttpClient):
            client = client.for_source(adapter.BASE_URL)
        try:
            markets = await adapter.crawl(client)
        except Exception as exc:
            await self._fail(job_id, f"Adapter failed: {type(exc).__name__}")
            await self._update_source_error(source_id, f"Adapter failed: {type(exc).__name__}")
            return

        inserted = updated = 0
        user_agent = f"RitterRadar/0.0 ({settings.geocoder_email})"
        # Several events can share one bad source address. Retry on the next
        # crawl, rather than repeating the same failed lookups for every row.
        locations: dict[tuple[str, str | None, str | None, str], GeoResult | None] = {}

        rejected = deferred = reversed_dates = 0
        crawl_started = datetime.now(UTC)
        if len(markets) > settings.max_crawl_records:
            raise ValueError("Event count exceeds crawl budget")
        for raw_market in markets:
            if time.monotonic() > deadline:
                raise TimeoutError("Crawl budget exceeded")
            try:
                mdata = validate_market(raw_market)
            except (ValueError, TypeError):
                rejected += 1
                continue
            await asyncio.sleep(0)
            if mdata.end_date < mdata.start_date:
                reversed_dates += 1
                continue
            if exclusion_reason(mdata.name, source_name):
                continue
            lat, lon, uncertain = None, None, False
            if mdata.latitude is not None and mdata.longitude is not None:
                # Adapter already resolved coordinates (e.g. from a JSON API)
                lat, lon, uncertain = mdata.latitude, mdata.longitude, False
            elif stored_coords := await asyncio.to_thread(_get_trusted_coordinates, mdata):
                # Avoid revalidating coordinates that already passed a prior crawl.
                lat, lon = stored_coords
            else:
                geo_query = _build_geo_query(mdata)
                if geo_query:
                    key = (mdata.country, mdata.postal_code, mdata.city, geo_query)
                    if key in locations:
                        result = locations[key]
                    else:
                        allow_network = time.monotonic() < geocode_until
                        result = await geocode(
                            geo_query,
                            user_agent,
                            country_code=mdata.country,
                            postal_code=mdata.postal_code,
                            city=mdata.city,
                            allow_network=allow_network,
                        )
                        if result is not None or allow_network:
                            locations[key] = result
                        else:
                            deferred += 1
                    if result:
                        lat, lon, uncertain = result.latitude, result.longitude, result.uncertain

            # SQLite work runs in a thread so API requests are served meanwhile.
            ins, upd = await asyncio.to_thread(
                _upsert_market, mdata, lat, lon, uncertain, source_name
            )
            inserted += ins
            updated += upd

        if deferred:
            logger.info(
                "Worker %d: %s — geocoding of %d events deferred to the next crawl",
                self._worker_id,
                source_name,
                deferred,
            )
        if reversed_dates:
            logger.warning(
                "Worker %d: %s — %d events rejected: end date before start date",
                self._worker_id,
                source_name,
                reversed_dates,
            )
        rejected += reversed_dates
        if rejected or (isinstance(client, PoliteHttpClient) and client.failures):
            # Events were stored, so the crawl counts as a success with a warning.
            message = (
                f"Partial crawl: {rejected} invalid records; upstream requests may have failed"
            )
            await self._complete(
                job_id, len(markets), inserted, updated, status="partial", error=message
            )
            await self._update_source_success(source_id, warning=message)
            logger.warning("Worker %d: %s — %s", self._worker_id, source_name, message)
            return
        await self._complete(job_id, len(markets), inserted, updated)
        await self._update_source_success(source_id)
        cutoff = crawl_started - timedelta(hours=1.5 * settings.crawl_interval_hours)
        withdrawn = await asyncio.to_thread(_withdraw_unseen, source_name, crawl_started, cutoff)
        if withdrawn < 0:
            logger.warning(
                "Worker %d: %s — crawl listed under half of the known events; nothing withdrawn",
                self._worker_id,
                source_name,
            )
        elif withdrawn:
            logger.info(
                "Worker %d: %s — %d events no longer listed, withdrawn",
                self._worker_id,
                source_name,
                withdrawn,
            )
        logger.info(
            "Worker %d: %s done — %d found, %d inserted, %d updated",
            self._worker_id,
            source_name,
            len(markets),
            inserted,
            updated,
        )

    async def _fail(self, job_id: int, error: str) -> None:
        """Best effort: a failing database must not end the worker loop."""

        def record() -> None:
            with Session(get_engine()) as session:
                job = session.get(CrawlJob, job_id)
                if job:
                    job.status = "failed"
                    job.finished_at = datetime.now(UTC)
                    job.error_message = error[:2000]
                    session.add(job)
                    session.commit()

        _best_effort(f"record failure of job {job_id}", record)
        logger.error("Job %d failed: %s", job_id, error)

    async def _complete(
        self,
        job_id: int,
        discovered: int,
        inserted: int,
        updated: int,
        status: str = "completed",
        error: str | None = None,
    ) -> None:
        with Session(get_engine()) as session:
            job = session.get(CrawlJob, job_id)
            if job:
                job.status = status
                job.finished_at = datetime.now(UTC)
                job.events_discovered = discovered
                job.events_inserted = inserted
                job.events_updated = updated
                job.error_message = error[:2000] if error else None
                session.add(job)
                session.commit()

    async def _update_source_error(self, source_id: int | None, error: str) -> None:
        if source_id is None:
            return

        def record() -> None:
            with Session(get_engine()) as session:
                src = session.get(Source, source_id)
                if src:
                    src.last_crawled_at = datetime.now(UTC)
                    src.last_error = error[:2000]
                    session.add(src)
                    session.commit()

        _best_effort(f"record error of source {source_id}", record)

    async def _update_source_success(
        self, source_id: int | None, warning: str | None = None
    ) -> None:
        """Record a (possibly partial) success; *warning* explains a partial crawl."""
        if source_id is None:
            return

        def record() -> None:
            with Session(get_engine()) as session:
                src = session.get(Source, source_id)
                if src:
                    now = datetime.now(UTC)
                    src.last_crawled_at = now
                    src.last_success_at = now
                    src.last_error = warning[:2000] if warning else None
                    session.add(src)
                    session.commit()

        _best_effort(f"record success of source {source_id}", record)


def _best_effort(action: str, write: Callable[[], None]) -> None:
    try:
        write()
    except Exception as exc:
        logger.error("Could not %s (%s)", action, type(exc).__name__)


def _job_source_id(job_id: int) -> int | None:
    try:
        with Session(get_engine()) as session:
            job = session.get(CrawlJob, job_id)
            return job.source_id if job else None
    except Exception as exc:
        logger.error("Could not look up job %d (%s)", job_id, type(exc).__name__)
        return None


def _build_geo_query(mdata: MarketData) -> str:
    parts = []
    if mdata.postal_code:
        parts.append(mdata.postal_code)
    if mdata.city:
        parts.append(mdata.city)
    if not parts and mdata.address:
        parts.append(mdata.address)
    return ", ".join(parts) if parts else ""


def _upsert_market(
    mdata: MarketData,
    lat: float | None,
    lon: float | None,
    uncertain: bool,
    source_name: str,
) -> tuple[int, int]:
    with Session(get_engine()) as session:
        existing = _find_existing_market(session, mdata, source_name)

        now = datetime.now(UTC)
        if existing is None:
            market = Market(
                name=mdata.name,
                market_type=mdata.market_type,
                start_date=mdata.start_date,
                end_date=mdata.end_date,
                address=mdata.address,
                city=mdata.city,
                postal_code=mdata.postal_code,
                country=mdata.country,
                latitude=lat,
                longitude=lon,
                geocode_uncertain=uncertain,
                program_text=mdata.program_text,
                original_text=mdata.original_text,
                source_url=mdata.source_url,
                source_name=source_name,
                confidence_score=mdata.confidence_score,
                created_at=now,
                updated_at=now,
                last_seen_at=now,
            )
            try:
                session.add(market)
                session.commit()
                return 1, 0
            except IntegrityError:
                session.rollback()
                return 0, 0
        else:
            # Enrich existing record with any data the new source adds.
            same_source = existing.source_name == source_name and (
                existing.source_url == mdata.source_url
            )
            location_changed = same_source and _location_changed(existing, mdata)
            # Only the source that owns the row may change its dates and program;
            # another source with different values would flip them every crawl.
            owner = existing.source_name == source_name
            if same_source and has_stable_event_url(source_name, mdata.source_url):
                existing.start_date = mdata.start_date
            if owner:
                existing.end_date = mdata.end_date
            existing.updated_at = now
            existing.last_seen_at = now
            existing.withdrawn = False
            # Adopt a corrected spelling that differs only in whitespace.
            if existing.name != mdata.name and _compact(existing.name) == _compact(mdata.name):
                existing.name = mdata.name
            # Fill in missing location fields
            if (existing.city is None or same_source) and mdata.city:
                existing.city = mdata.city
            if (existing.postal_code is None or same_source) and mdata.postal_code:
                existing.postal_code = mdata.postal_code
            if (existing.address is None or same_source) and mdata.address:
                existing.address = mdata.address
            if same_source:
                existing.market_type = mdata.market_type
            # "DE" is the MarketData default, so a source reporting another
            # country corrects it; a known country is never reset to the default.
            if (existing.country == "DE" or same_source) and mdata.country != "DE":
                existing.country = mdata.country
            # A validated recrawl may repair an older low-confidence result.
            if location_changed or (
                lat is not None and (existing.latitude is None or existing.geocode_uncertain)
            ):
                existing.latitude = lat
                existing.longitude = lon
                existing.geocode_uncertain = uncertain
            if mdata.program_text and (owner or not existing.program_text):
                existing.program_text = mdata.program_text
            if mdata.original_text and len(mdata.original_text) > len(existing.original_text or ""):
                existing.original_text = mdata.original_text
            session.add(existing)
            session.commit()
            return 0, 1


def _naive_utc(value: datetime) -> datetime:
    """SQLite returns naive datetimes; compare everything as naive UTC."""
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _withdraw_unseen(source_name: str, started: datetime, cutoff: datetime) -> int:
    """Withdraw upcoming events of *source_name* that no source listed since *cutoff*.

    Runs only after a complete crawl. Returns -1 without changes when this
    crawl saw fewer than half of the source's active upcoming events, which
    points to a broken scrape rather than cancelled events.
    """
    with Session(get_engine()) as session:
        rows = session.exec(
            select(Market).where(
                Market.source_name == source_name,
                Market.withdrawn == False,  # noqa: E712 — SQL expression
                Market.end_date >= date.today(),
            )
        ).all()
        start, limit = _naive_utc(started), _naive_utc(cutoff)
        seen = sum(1 for m in rows if m.last_seen_at and _naive_utc(m.last_seen_at) >= start)
        if seen * 2 < len(rows):
            return -1
        stale = [m for m in rows if m.last_seen_at is None or _naive_utc(m.last_seen_at) < limit]
        for market in stale:
            market.withdrawn = True
            session.add(market)
        session.commit()
        return len(stale)


def _location_changed(existing: Market, mdata: MarketData) -> bool:
    """New nonempty address data must be checked before reusing coordinates."""
    return any(
        new and new != old
        for old, new in (
            (existing.city, mdata.city),
            (existing.postal_code, mdata.postal_code),
            (existing.address, mdata.address),
            (existing.country, mdata.country if mdata.country != "DE" else existing.country),
        )
    )


def _get_trusted_coordinates(mdata: MarketData) -> tuple[float, float] | None:
    with Session(get_engine()) as session:
        existing = _find_existing_market(session, mdata)
        if (
            existing is None
            or existing.geocode_uncertain
            or existing.latitude is None
            or existing.longitude is None
            or _location_changed(existing, mdata)
        ):
            return None
        return existing.latitude, existing.longitude


def _find_existing_market(
    session: Session, mdata: MarketData, source_name: str = ""
) -> Market | None:
    existing = None

    # Phase 1a — cross-source dedup via postal code (most reliable).
    if mdata.postal_code:
        existing = session.exec(
            select(Market).where(
                Market.name == mdata.name,
                Market.start_date == mdata.start_date,
                Market.postal_code == mdata.postal_code,
                Market.country == mdata.country,
            )
        ).first()

    # Phase 1b — cross-source dedup via city when no PLZ available.
    # Catches cases where one source has PLZ and the other doesn't.
    if existing is None and mdata.city:
        existing = session.exec(
            select(Market).where(
                Market.name == mdata.name,
                Market.start_date == mdata.start_date,
                Market.city == mdata.city,
                Market.country == mdata.country,
            )
        ).first()

    # Phase 2 — same-source re-crawl: match by source URL.
    if existing is None:
        existing = session.exec(
            select(Market).where(
                Market.name == mdata.name,
                Market.start_date == mdata.start_date,
                Market.source_url == mdata.source_url,
            )
        ).first()

    # Phase 3 — same-source re-crawl where only the name's whitespace changed,
    # e.g. after an adapter stopped gluing "Mittelaltermeile<br/>Altstadtfest".
    if existing is None:
        existing = session.exec(
            select(Market).where(
                func.replace(Market.name, " ", "") == _compact(mdata.name),
                Market.start_date == mdata.start_date,
                Market.source_url == mdata.source_url,
            )
        ).first()

    if existing is None and has_stable_event_url(source_name, mdata.source_url):
        existing = session.exec(
            select(Market)
            .where(
                Market.source_name == source_name,
                Market.source_url == mdata.source_url,
                Market.start_date <= mdata.end_date,
                Market.end_date >= mdata.start_date,
            )
            .order_by(Market.updated_at.desc())  # type: ignore[attr-defined]
        ).first()

    return existing


def _compact(name: str) -> str:
    return name.replace(" ", "")
