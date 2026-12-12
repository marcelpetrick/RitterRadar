#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline browser regression test with an isolated database and real FastAPI app.

Install with pip install -e '.[browser]' and python -m playwright install chromium.
Set RITTERRADAR_BROWSER_EXECUTABLE to use an existing Chromium installation.
No live sources, tiles, fonts, geocoder, or personal database are used.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
from sqlmodel import Session, SQLModel, create_engine

import ritterradar.models  # noqa: F401 — register the complete schema
from ritterradar.models.market import Market

ROOT = Path(__file__).resolve().parents[1]


def seed_database(path: Path) -> None:
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    rows = [
        {"name": "Ritterfest am Kloster", "market_type": "medieval"},
        {"name": "Wikingerfest am See", "market_type": "viking"},
        # A longer duplicate with no coordinates must not replace the mapped row.
        {"name": "Ritterfest am Kloster 2026", "latitude": None, "longitude": None},
        {"name": "Ritterfest am Kloster", "country": "CH"},
        {
            "name": "Mittelalterfest über die Monatsgrenze",
            "start_date": date(2026, 8, 30),
            "end_date": date(2026, 9, 2),
        },
        {"name": "ABGESAGT Ritterfest"},
        {"name": "Römerfest Carnuntum"},
        {"name": "Mähen mit der Sense", "source_name": "Fyndling.de"},
    ]
    with Session(engine) as session:
        for i, overrides in enumerate(rows):
            values = {
                "name": "",
                "start_date": date(2026, 9, 19),
                "end_date": date(2026, 9, 20),
                "city": "Teststadt",
                "postal_code": "12345",
                "country": "DE",
                "latitude": 51.0,
                "longitude": 10.0,
                "source_name": "Browser fixture",
                "source_url": f"https://example.invalid/event/{i}",
            }
            values.update(overrides)
            session.add(Market(**values))
        session.commit()
    engine.dispose()


def check_browser(base_url: str) -> None:
    executable = os.environ.get("RITTERRADAR_BROWSER_EXECUTABLE") or shutil.which("chromium")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable)
        try:
            page = browser.new_page()
            errors = []
            tile_referrers = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def route_request(route):
                if route.request.url.startswith(base_url + "/"):
                    route.continue_()
                    return
                if route.request.url.startswith("https://tile.openstreetmap.org/"):
                    tile_referrers.append(route.request.headers.get("referer"))
                route.abort()

            page.route(
                "**/*",
                route_request,
            )
            page.clock.install(time=datetime(2026, 9, 20, 12, tzinfo=UTC))
            page.goto(base_url, wait_until="domcontentloaded")
            page.locator("#month-to").select_option("2026-09")
            page.locator("#btn-apply").click()
            expect(page.locator("#preview-count")).to_have_text("4")
            page.locator("#preview-toggle").click()
            expect(page.locator(".preview-row")).to_have_count(4)
            expect(page.locator("#preview-list")).to_contain_text("Monatsgrenze")
            expect(page.locator("#preview-list")).not_to_contain_text("ABGESAGT")
            expect(page.locator("#preview-list")).not_to_contain_text("Römerfest")
            expect(page.locator("#preview-list")).not_to_contain_text("Sense")
            expect(page.locator("#preview-list")).not_to_contain_text("Kloster 2026")
            expect(page.locator(".rr-marker")).to_have_count(4)
            assert tile_referrers and set(tile_referrers) == {base_url + "/"}, tile_referrers
            for label in page.locator(".preview-date").all():
                assert label.evaluate("el => el.scrollWidth <= el.clientWidth"), (
                    "Date range must not overlap the event name"
                )

            # One marker must retain links to every source of the same event.
            page.evaluate("""async () => {
                const { dedupeMarkets } = await import('/static/js/market-dedup.js');
                const base = { start_date: '2026-10-02', end_date: '2026-10-04',
                    postal_code: '85567', city: 'Grafing', country: 'DE',
                    latitude: 48, longitude: 11, market_type: 'medieval' };
                const merged = dedupeMarkets([
                    { ...base, id: 1, name: 'Mittelaltermarkt Grafing',
                        source_name: 'Vehi Mercatus',
                        source_url: 'https://vehi-mercatus.de/marktkalender/' +
                            'mittelaltermarkt-grafing-2026/' },
                    { ...base, id: 2, name: 'Mittelaltermarkt Grafing 2026',
                        source_name: 'Anderer Kalender',
                        source_url: 'https://example.org/grafing' },
                ]);
                if (merged.length !== 1 || merged[0].source_links.length !== 2) {
                    throw new Error('Duplicate sources were lost');
                }
                window.dispatchEvent(new CustomEvent('market-selected', { detail: merged[0] }));
            }""")
            expect(page.locator(".detail-source-link")).to_have_count(2)
            expect(page.locator(".detail-source-link").first).to_have_attribute(
                "href", "https://vehi-mercatus.de/marktkalender/mittelaltermarkt-grafing-2026/"
            )

            # Stored/geocoder labels must be text, not an HTML execution sink.
            page.evaluate("""async () => {
                const m = await import('/static/js/map.js');
                m.setHomePin(51, 10, '<img src=x onerror="window.auditXss=1">');
            }""")
            page.locator(".leaflet-marker-icon").last.dispatch_event("mouseover")
            expect(page.locator(".leaflet-tooltip")).to_contain_text("<img src=x")
            assert page.evaluate("window.auditXss") is None
            page.mouse.move(0, 0)

            # Distinct events sharing a postcode survive; clearing types shows none.
            for checkbox in page.locator("#type-filters input").all():
                checkbox.uncheck()
            page.locator("#btn-apply").click()
            expect(page.locator("#preview-count")).to_have_text("0")
            expect(page.locator(".rr-marker")).to_have_count(0)
            page.locator('#type-filters input[value="viking"]').check()
            page.locator("#btn-apply").click()
            expect(page.locator("#preview-count")).to_have_text("1")
            expect(page.locator("#preview-list")).to_contain_text("Wikingerfest am See")

            page.locator("#month-from").select_option("2026-10")
            page.locator("#btn-apply").click()
            expect(page.locator("#preview-count")).to_have_text("0")

            # A source-event link opens its deduplicated listing directly.
            page.goto(base_url + "/?event=wikingerfest", wait_until="domcontentloaded")
            expect(page.locator("#detail-panel")).to_be_visible()
            expect(page.locator("#detail-panel")).to_contain_text("Wikingerfest am See")
            assert not errors, errors
            check_rejected_requests_and_crawler_log(browser, base_url)
        finally:
            browser.close()


def _job(job_id: int, source: str, status: str, **extra: object) -> dict[str, object]:
    return {
        "id": job_id,
        "source_name": source,
        "status": status,
        "started_at": None,
        "finished_at": None,
        "events_discovered": 3,
        "events_inserted": 1,
        "error_message": None,
        **extra,
    }


def check_rejected_requests_and_crawler_log(browser, base_url: str) -> None:
    """Rejected writes must be reported; crawler logs must follow job ids."""
    page = browser.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    # The backend counts only the latest jobs, so a full window keeps
    # "completed" constant while new jobs keep finishing.
    old_jobs = [_job(i, f"Alt {i}", "completed") for i in range(100, 80, -1)]
    status: dict[str, object] = {"completed": 100, "failed": 0, "recent_jobs": old_jobs}
    geocode_status = {"code": 429}
    market_requests: list[str] = []

    def route_request(route):
        request = route.request
        url = request.url
        path = url.removeprefix(base_url).split("?")[0]
        if path == "/api/markets":
            market_requests.append(url)
        if path == "/api/crawl/status":
            route.fulfill(json=status)
        elif path == "/api/crawl/geo-progress":
            route.fulfill(json={"total": 0, "geocoded": 0, "pending": 0})
        elif path == "/api/crawl/trigger":
            route.fulfill(status=429, json={"detail": "Too many requests"})
        elif path == "/api/settings/geocode":
            if geocode_status["code"] != 200:
                route.fulfill(status=geocode_status["code"], json={"detail": "limited"})
            else:
                route.fulfill(
                    json={
                        "found": True,
                        "latitude": 48.0,
                        "longitude": 11.0,
                        "display_name": "Abgelehnter Ort",
                        "uncertain": False,
                    }
                )
        elif (
            (path == "/api/settings" and request.method == "PUT")
            or path == "/api/settings/history"
            or (path.startswith("/api/markets/") and path.endswith("/hide"))
        ):
            route.fulfill(status=403, json={"detail": "Forbidden"})
        elif url.startswith(base_url + "/"):
            route.continue_()
        else:
            route.abort()

    try:
        page.route("**/*", route_request)
        page.clock.install(time=datetime(2026, 9, 20, 12, tzinfo=UTC))
        page.goto(base_url, wait_until="domcontentloaded")
        log = page.locator("#log-list")
        expect(page.locator("#status-completed")).to_have_text("100 fertig")
        expect(page.locator("#status-partial")).to_have_text("0 teilweise")

        # New jobs finish while the completed count stays at 100. Jobs seen
        # while still queued or running (103, 104) are logged once they
        # finish; jobs above the highest id seen (105, 106) are new as well.
        status["recent_jobs"] = [
            _job(104, "Laeuft noch", "running"),
            _job(103, "Teilquelle", "pending"),
            *old_jobs[:18],
        ]
        page.clock.run_for(4_100)
        expect(page.locator("#status-running")).to_have_text("0 läuft")
        status.update(
            completed=100,
            partial=1,
            failed=1,
            recent_jobs=[
                _job(106, "Neue Quelle", "completed"),
                _job(105, "Leere Quelle", "skipped"),
                _job(104, "Laeuft noch", "failed", error_message="Zeitlimit"),
                _job(103, "Teilquelle", "partial", error_message="2 Anfragen fehlgeschlagen"),
                *old_jobs[:16],
            ],
        )
        page.clock.run_for(4_100)
        expect(log).to_contain_text("Crawler fertig: Neue Quelle — 3 Funde, 1 neu")
        expect(log).to_contain_text("Crawler teilweise fertig: Teilquelle")
        expect(log).to_contain_text("Crawler-Fehler: Laeuft noch — Zeitlimit")
        expect(log).not_to_contain_text("Crawler fertig: Alt")
        expect(page.locator("#status-partial")).to_have_text("1 teilweise")
        partial = page.locator(".job-status.partial")
        expect(partial).to_have_text("Teilweise")
        assert partial.evaluate("el => getComputedStyle(el).color") == "rgb(224, 160, 48)"
        expect(page.locator(".job-status.failed")).to_have_text("Fehler")
        # Repeated polls of the same jobs do not log them again.
        page.clock.run_for(4_100)
        assert page.locator(".log-msg", has_text="Neue Quelle").count() == 1

        # A missing "partial" key from an older backend counts as zero.
        status.pop("partial")
        page.clock.run_for(4_100)
        expect(page.locator("#status-partial")).to_have_text("0 teilweise")

        home_status = page.locator("#home-status")
        page.locator("#home-input").fill("Abgelehnter Ort")
        page.locator("#btn-geocode").click()
        expect(home_status).to_have_text(
            "Ortssuche fehlgeschlagen: Zu viele Anfragen, bitte später erneut versuchen (HTTP 429)"
        )
        geocode_status["code"] = 200
        page.locator("#btn-geocode").click()
        expect(home_status).to_have_text(
            "Heimatort konnte nicht gespeichert werden: Zugriff verweigert (HTTP 403)"
        )
        expect(home_status).to_have_class("home-status err")
        expect(log).not_to_contain_text("Heimatort gesetzt")
        page.locator("#btn-apply").click()
        expect(log).to_contain_text("Filter angewendet")
        page.wait_for_timeout(200)
        assert market_requests, "the map must still load markets"
        assert not any("lat=" in url for url in market_requests), market_requests

        page.locator("#btn-trigger-crawl").click()
        expect(log).to_contain_text(
            "Crawl konnte nicht gestartet werden: Zu viele Anfragen, bitte später erneut "
            "versuchen (HTTP 429)"
        )

        page.locator("#clear-home").click()
        expect(home_status).to_have_text("Löschen fehlgeschlagen: Zugriff verweigert (HTTP 403)")

        page.evaluate("""() => window.dispatchEvent(new CustomEvent('market-selected', {
            detail: { id: 1, name: 'Ausblendtest', market_type: 'medieval',
                start_date: '2026-09-19', end_date: '2026-09-20', hidden: false,
                source_name: 'Fixture', source_url: 'https://example.invalid/1' } }))""")
        page.locator("#btn-hide-market").click()
        expect(log).to_contain_text("Ausblenden fehlgeschlagen: Zugriff verweigert (HTTP 403)")
        expect(page.locator("#btn-hide-market")).to_contain_text("Ausblenden")
        assert not errors, errors
    finally:
        page.close()


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="ritterradar-browser-") as temporary:
        work = Path(temporary)
        db_path = work / "test.db"
        seed_database(db_path)
        sources = work / "sources.yaml"
        sources.write_text("sources: []\n")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        env.update(
            RITTERRADAR_DB_PATH=str(db_path),
            RITTERRADAR_SOURCES_FILE=str(sources),
            RITTERRADAR_WORKERS="0",
            RITTERRADAR_HOST="127.0.0.1",
            RITTERRADAR_PORT=str(port),
        )
        with (work / "server.log").open("w+") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "ritterradar.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                for _ in range(100):
                    if process.poll() is not None:
                        raise RuntimeError("Browser fixture server exited early")
                    try:
                        with urllib.request.urlopen(base_url + "/health", timeout=1) as response:
                            assert json.load(response) == {"status": "ok"}
                        break
                    except urllib.error.URLError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Browser fixture server failed to start")
                check_browser(base_url)
            except Exception:
                log.seek(0)
                print(log.read(), file=sys.stderr)
                raise
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    print(
        "Browser regression tests passed (month overlap, scope, duplicates, category filters, "
        "rejected requests, crawler job log)."
    )


if __name__ == "__main__":
    main()
