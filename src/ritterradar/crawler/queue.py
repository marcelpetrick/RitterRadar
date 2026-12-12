# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""CrawlQueue — manages job lifecycle and spawns CrawlWorker tasks."""

import asyncio
import contextlib
import logging
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import yaml
from sqlmodel import Session, select

from ritterradar.config import Settings
from ritterradar.crawler.worker import CrawlWorker
from ritterradar.database.engine import get_engine
from ritterradar.models.crawl_job import CrawlJob
from ritterradar.models.source import Source

logger = logging.getLogger(__name__)
# Extra time a job may take beyond crawl_timeout_seconds before it counts as stale.
_STALE_MARGIN_SECONDS = 60.0


class CrawlQueue:
    """Orchestrates background crawling.

    On ``start()``:

    1. Seeds the Source table from sources.yaml (upsert by name; sources no
       longer listed are disabled) and closes jobs left by a previous process.
    2. Enqueues a CrawlJob for every enabled source.
    3. Spawns ``N`` CrawlWorker tasks that drain the queue, plus a scheduler
       that re-enqueues sources whose ``crawl_interval_hours`` has elapsed.

    On ``stop()``: Cancels the scheduler and the workers, waits for them, marks
    unfinished jobs as interrupted and drains the remaining queued job ids.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._queue: asyncio.Queue[int | None] = asyncio.Queue(maxsize=settings.queue_limit)
        self._workers: list[CrawlWorker] = []
        self._scheduler: asyncio.Task[None] | None = None
        self._last_trigger: float | None = None
        # Monotonic enqueue time per pending job, used to detect stale jobs.
        self._enqueued_at: dict[int, float] = {}

    async def start(self) -> None:
        self._seed_sources()
        self._recover_interrupted_jobs()
        if not self._settings.offline and self._settings.workers:
            self._enqueue_all()
        for i in range(0 if self._settings.offline else self._settings.workers):
            w = CrawlWorker(self._queue, worker_id=i)
            w.start()
            self._workers.append(w)
        if self._workers:
            self._scheduler = asyncio.create_task(self._schedule())
        logger.info("CrawlQueue: started %d workers", self._settings.workers)

    async def stop(self) -> None:
        if self._scheduler:
            self._scheduler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scheduler
        for w in self._workers:
            await w.stop()
        self._recover_interrupted_jobs()
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
        logger.info("CrawlQueue: all workers stopped")

    async def _schedule(self) -> None:
        while True:
            await asyncio.sleep(self._settings.crawl_interval_hours * 3600)
            self._enqueue_all(due_only=True)

    def enqueue_all(self) -> int:
        """Re-read sources.yaml, then enqueue every enabled source now.

        Coalesces active work and throttles repeated manual triggers.
        """
        now = time.monotonic()
        if (
            self._settings.offline
            or not self._settings.workers
            or (self._last_trigger is not None and now - self._last_trigger < 60)
        ):
            return 0
        self._last_trigger = now
        self._seed_sources()
        return self._enqueue_all()

    def _seed_sources(self) -> None:
        sources_file = Path(self._settings.sources_file)
        if not sources_file.exists():
            logger.warning("Sources file not found: %s", sources_file)
            return

        with open(sources_file, encoding="utf-8") as fh:
            config = yaml.safe_load(fh)

        if not isinstance(config, dict) or not isinstance(config.get("sources"), list):
            logger.warning("sources.yaml missing 'sources' key")
            return

        entries = [entry for entry in config["sources"] if isinstance(entry, dict)]
        with Session(get_engine()) as session:
            for entry in entries:
                name = entry.get("name", "")
                interval = self._interval_hours(entry.get("crawl_interval_hours"))
                existing = session.exec(select(Source).where(Source.name == name)).first()
                if existing is None:
                    session.add(
                        Source(
                            name=name,
                            base_url=entry.get("url", ""),
                            adapter_name=entry.get("adapter", ""),
                            enabled=entry.get("enabled", True),
                            crawl_interval_hours=interval,
                        )
                    )
                else:
                    existing.base_url = entry.get("url", existing.base_url)
                    existing.adapter_name = entry.get("adapter", existing.adapter_name)
                    existing.enabled = entry.get("enabled", True)
                    existing.crawl_interval_hours = interval
                    session.add(existing)
            # A source removed from the file must stop being crawled.
            names = {entry.get("name", "") for entry in entries}
            for source in session.exec(select(Source).where(Source.enabled == True)).all():  # noqa: E712
                if source.name not in names:
                    source.enabled = False
                    session.add(source)
                    logger.info("CrawlQueue: disabled source no longer configured: %s", source.name)
            session.commit()
        logger.info("CrawlQueue: sources seeded from %s", sources_file)

    def _recover_interrupted_jobs(self) -> int:
        """Close jobs orphaned when a previous application process stopped."""
        recovered = 0
        finished_at = datetime.now(UTC)
        with Session(get_engine()) as session:
            jobs = session.exec(
                select(CrawlJob).where(cast(Any, CrawlJob.status).in_(("pending", "running")))
            ).all()
            for job in jobs:
                job.status = "skipped"
                job.finished_at = finished_at
                job.error_message = "Interrupted by application shutdown"
                session.add(job)
                recovered += 1
            session.commit()
        if recovered:
            logger.warning("CrawlQueue: marked %d interrupted jobs as skipped", recovered)
        return recovered

    def _interval_hours(self, value: object) -> int:
        """Whole hours for the integer column; fractions round up, never below one."""
        if value is None or isinstance(value, bool):
            value = self._settings.crawl_interval_hours
        try:
            hours = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            hours = self._settings.crawl_interval_hours
        if not math.isfinite(hours):
            hours = self._settings.crawl_interval_hours
        return max(1, math.ceil(hours))

    def _is_due(self, source: Source, now: datetime) -> bool:
        if source.last_crawled_at is None:
            return True
        elapsed_hours = (now - _as_utc(source.last_crawled_at)).total_seconds() / 3600
        # Half a scheduler tick of slack keeps the crawl's own duration from
        # postponing a due source to the following tick.
        slack = self._settings.crawl_interval_hours / 2
        return elapsed_hours + slack >= source.crawl_interval_hours

    def _active_source_ids(self, session: Session) -> set[int]:
        """Return sources with live jobs; fail jobs that outlived every deadline."""
        now, mono_now = datetime.now(UTC), time.monotonic()
        running_limit = self._settings.crawl_timeout_seconds + _STALE_MARGIN_SECONDS
        # A pending job may wait for every queued job ahead of it to time out.
        waves = 1 + math.ceil(self._settings.queue_limit / max(self._settings.workers, 1))
        pending_limit = running_limit * waves
        active: set[int] = set()
        pending: set[int] = set()
        jobs = session.exec(
            select(CrawlJob).where(cast(Any, CrawlJob.status).in_(("pending", "running")))
        ).all()
        for job in jobs:
            if job.status == "running":
                started = job.started_at
                stale = started is None or (now - _as_utc(started)).total_seconds() > running_limit
            else:
                enqueued = self._enqueued_at.get(job.id or 0)
                stale = enqueued is None or mono_now - enqueued > pending_limit
            if stale:
                job.status = "failed"
                job.finished_at = now
                job.error_message = "Stale job reset"
                session.add(job)
                logger.warning("CrawlQueue: reset stale job %s for %s", job.id, job.source_name)
                continue
            active.add(job.source_id)
            if job.status == "pending" and job.id is not None:
                pending.add(job.id)
        session.commit()
        self._enqueued_at = {k: v for k, v in self._enqueued_at.items() if k in pending}
        return active

    def _enqueue_all(self, due_only: bool = False) -> int:
        if self._settings.offline or not self._settings.workers:
            return 0
        count = 0
        now = datetime.now(UTC)
        with Session(get_engine()) as session:
            active = self._active_source_ids(session)
            sources = session.exec(select(Source).where(Source.enabled == True)).all()  # noqa: E712
            for source in sources:
                if source.id in active or self._queue.full():
                    continue
                if due_only and not self._is_due(source, now):
                    continue
                job = CrawlJob(
                    source_id=source.id or 0,
                    source_name=source.name,
                    status="pending",
                )
                session.add(job)
                session.flush()
                job_id = job.id
                session.commit()
                if job_id is not None:
                    self._enqueued_at[job_id] = time.monotonic()
                    self._queue.put_nowait(job_id)
                    count += 1
        logger.info("CrawlQueue: enqueued %d jobs", count)
        return count

    def get_status(self) -> dict[str, object]:
        """Return a summary of queue and recent job states."""
        with Session(get_engine()) as session:
            jobs = session.exec(
                select(CrawlJob).order_by(CrawlJob.id.desc()).limit(100)  # type: ignore[union-attr]
            ).all()

        counts: dict[str, int] = {
            "pending": 0,
            "running": 0,
            "completed": 0,
            "partial": 0,
            "failed": 0,
            "skipped": 0,
        }
        for job in jobs:
            if job.status in counts:
                counts[job.status] += 1

        return {
            "count_scope": "last_100_jobs",
            "queue_size": self._queue.qsize(),
            "workers": len(self._workers),
            **counts,
            "recent_jobs": [
                {
                    "id": j.id,
                    "source_name": j.source_name,
                    "status": j.status,
                    "started_at": j.started_at.isoformat() if j.started_at else None,
                    "finished_at": j.finished_at.isoformat() if j.finished_at else None,
                    "events_discovered": j.events_discovered,
                    "events_inserted": j.events_inserted,
                    "error_message": j.error_message,
                }
                for j in jobs[:20]
            ],
        }


def _as_utc(value: datetime) -> datetime:
    """SQLite returns naive datetimes; the application stores them in UTC."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)
