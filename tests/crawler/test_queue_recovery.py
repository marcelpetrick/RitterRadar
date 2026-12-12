# SPDX-License-Identifier: GPL-3.0-or-later
"""Crawl queue: stale jobs, per-source intervals and source file reloads."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, select

from ritterradar.config import Settings
from ritterradar.crawler.queue import CrawlQueue
from ritterradar.models.crawl_job import CrawlJob
from ritterradar.models.source import Source


def _yaml(path, *entries: str) -> None:
    body = "".join(
        f'  - name: "{name}"\n    url: "https://example.com"\n    adapter: "generic_table"\n{extra}'
        for name, extra in (
            entry.split("|", 1) if "|" in entry else (entry, "") for entry in entries
        )
    )
    path.write_text("sources:\n" + body, encoding="utf-8")


def _source(session: Session, name: str) -> Source:
    source = session.exec(select(Source).where(Source.name == name)).one()
    session.refresh(source)
    return source


def _queue(tmp_path, **kwargs) -> CrawlQueue:
    settings = Settings(workers=1, offline=False, sources_file=tmp_path / "sources.yaml", **kwargs)
    return CrawlQueue(settings)


def _jobs(session: Session, source_id: int | None) -> list[CrawlJob]:
    session.expire_all()
    return list(session.exec(select(CrawlJob).where(CrawlJob.source_id == source_id)).all())


def test_seeding_disables_removed_sources_and_reenables_returning_ones(tmp_path, session):
    queue = _queue(tmp_path)
    _yaml(tmp_path / "sources.yaml", "Seed kept source", "Seed removed source")
    queue._seed_sources()
    _yaml(tmp_path / "sources.yaml", "Seed kept source")
    queue._seed_sources()

    assert _source(session, "Seed kept source").enabled is True
    assert _source(session, "Seed removed source").enabled is False

    _yaml(tmp_path / "sources.yaml", "Seed kept source", "Seed removed source")
    queue._seed_sources()
    assert _source(session, "Seed removed source").enabled is True


def test_null_source_list_changes_nothing(tmp_path, session):
    queue = _queue(tmp_path)
    _yaml(tmp_path / "sources.yaml", "Seed null list source")
    queue._seed_sources()
    (tmp_path / "sources.yaml").write_text("sources:\n", encoding="utf-8")
    queue._seed_sources()
    assert _source(session, "Seed null list source").enabled is True


@pytest.mark.parametrize(
    "value,expected",
    [("1.5", 2), ("0.2", 1), ("48", 48), ('"often"', 3), (".inf", 3), ("true", 3)],
)
def test_crawl_interval_is_stored_in_whole_hours(tmp_path, session, value, expected):
    queue = _queue(tmp_path, crawl_interval_hours=2.5)
    name = f"Seed interval {value.strip('"')}"
    _yaml(tmp_path / "sources.yaml", f"{name}|    crawl_interval_hours: {value}\n")
    queue._seed_sources()
    assert _source(session, name).crawl_interval_hours == expected


def test_missing_crawl_interval_follows_the_global_setting(tmp_path, session):
    _yaml(tmp_path / "sources.yaml", "Seed default interval")
    _queue(tmp_path, crawl_interval_hours=0.5)._seed_sources()
    assert _source(session, "Seed default interval").crawl_interval_hours == 1


def test_manual_trigger_rereads_the_sources_file(tmp_path, session, monkeypatch):
    queue = _queue(tmp_path)
    _yaml(tmp_path / "sources.yaml", "Trigger old source")
    queue._seed_sources()
    _yaml(tmp_path / "sources.yaml", "Trigger new source")
    monkeypatch.setattr("ritterradar.crawler.queue.time.monotonic", lambda: 1000.0)

    assert queue.enqueue_all() == 1

    new, old = _source(session, "Trigger new source"), _source(session, "Trigger old source")
    assert [job.status for job in _jobs(session, new.id)] == ["pending"]
    assert old.enabled is False and _jobs(session, old.id) == []


def test_stale_jobs_are_failed_and_their_sources_enqueued_again(tmp_path, session):
    queue = _queue(tmp_path, crawl_timeout_seconds=60)
    names = ("Stale running", "Fresh running", "Stale pending")
    _yaml(tmp_path / "sources.yaml", *names)
    queue._seed_sources()
    stale_run, fresh_run, stale_pending = (_source(session, name) for name in names)
    now = datetime.now(UTC)
    session.add_all(
        [
            CrawlJob(
                source_id=stale_run.id or 0,
                source_name=stale_run.name,
                status="running",
                started_at=now - timedelta(seconds=200),
            ),
            CrawlJob(
                source_id=fresh_run.id or 0,
                source_name=fresh_run.name,
                status="running",
                started_at=now - timedelta(seconds=10),
            ),
            # A pending job the queue never enqueued (e.g. lost worker) is stale.
            CrawlJob(source_id=stale_pending.id or 0, source_name=stale_pending.name),
        ]
    )
    session.commit()

    assert queue._enqueue_all() == 2

    for source in (stale_run, stale_pending):
        jobs = _jobs(session, source.id)
        assert (jobs[0].status, jobs[0].error_message) == ("failed", "Stale job reset")
        assert jobs[0].finished_at is not None and jobs[1].status == "pending"
    assert [job.status for job in _jobs(session, fresh_run.id)] == ["running"]

    # The freshly enqueued pending jobs are tracked and coalesce later calls.
    assert queue._enqueue_all() == 0
    assert queue.get_status()["queue_size"] == 2


def test_pending_job_waiting_too_long_is_reset(tmp_path, session, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("ritterradar.crawler.queue.time.monotonic", lambda: clock[0])
    queue = _queue(tmp_path, crawl_timeout_seconds=60, queue_limit=1)
    _yaml(tmp_path / "sources.yaml", "Slow pending")
    queue._seed_sources()
    assert queue._enqueue_all() == 1
    queue._queue.get_nowait()  # a worker took the id but never updated the job

    clock[0] = 239.0  # within (timeout + margin) * (1 + queue_limit / workers)
    assert queue._enqueue_all() == 0
    clock[0] = 241.0
    assert queue._enqueue_all() == 1
    jobs = _jobs(session, _source(session, "Slow pending").id)
    assert [job.status for job in jobs] == ["failed", "pending"]


def test_scheduler_only_enqueues_sources_whose_interval_elapsed(tmp_path, session):
    queue = _queue(tmp_path, crawl_interval_hours=24)
    names = ("Due never crawled", "Due daily", "Not due weekly")
    _yaml(
        tmp_path / "sources.yaml",
        names[0],
        f"{names[1]}|    crawl_interval_hours: 24\n",
        f"{names[2]}|    crawl_interval_hours: 168\n",
    )
    queue._seed_sources()
    crawled = datetime.now(UTC) - timedelta(hours=23, minutes=50)
    for name in names[1:]:
        source = _source(session, name)
        source.last_crawled_at = crawled
        session.add(source)
    session.commit()

    assert queue._enqueue_all(due_only=True) == 2
    assert _jobs(session, _source(session, names[2]).id) == []
    # A manual or startup enqueue ignores the interval.
    assert queue._enqueue_all() == 1


def test_status_counts_partial_jobs(session):
    session.add(CrawlJob(source_id=905, source_name="Partial status job", status="partial"))
    session.commit()
    status = CrawlQueue(Settings(workers=0)).get_status()
    assert status["partial"] >= 1
    assert status["recent_jobs"][0]["status"] == "partial"
