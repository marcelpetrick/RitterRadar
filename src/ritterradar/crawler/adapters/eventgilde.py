# SPDX-License-Identifier: GPL-3.0-or-later
"""Adapter for eventgilde.com — German medieval, LARP and fantasy event calendar.

EventGilde is a Nuxt site with one prerendered page per year. The visible
markup only renders the first few event cards, but every page embeds the full
event list in Nuxt's ``__NUXT_DATA__`` payload, which is parsed instead of the
markup. robots.txt allows these paths (only /login, /bildernachweis,
/debug-calendar and /event/_* are disallowed).

Page URLs:
    https://www.eventgilde.com/mittelaltermaerkte/{YEAR}
    (the current year's page may already be gone in December; the next year's
    page also lists the remaining dates of the current year)

Payload: ``<script type="application/json" id="__NUXT_DATA__">`` holds a flat
devalue array where objects reference their values by array index::

    data["jahr-events-2027"].events = [
      {"slug": "...", "title": "...", "category": "market", "subgenre": null,
       "dates": [{"status": "EventScheduled",
                  "startDate": "2027-05-29T11:00:00+02:00", "endDate": null,
                  "location": {"name": "Venue",
                               "address": {"addressLocality": "City",
                                           "postalCode": "12345",
                                           "addressRegion": "Hessen"},
                               "geo": {"latitude": 50.1, "longitude": 8.6}}}]}]

Multi-day events are usually split into one date entry per day; consecutive
days at the same place are merged into one record. Cancelled dates are skipped.
Event URLs (/event/{slug}) stay the same when an event's dates change.

Verified: 2026-12-11.
"""

import json
import logging
import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any

from bs4 import BeautifulSoup, Tag

from ritterradar.config import get_settings
from ritterradar.crawler.base_adapter import AbstractCrawlerAdapter, MarketData
from ritterradar.crawler.http_client import PoliteHttpClient
from ritterradar.crawler.registry import register

logger = logging.getLogger(__name__)

__version__ = "0.1.0"
_VERIFIED_DATE = "2026-12-11"

_BASE = "https://www.eventgilde.com"
_YEAR_URL = _BASE + "/mittelaltermaerkte/{year}"
_EVENT_URL = _BASE + "/event/{slug}"


def _today() -> date:
    return date.today()


#: Year pages fetched per crawl: the current and the next year.
YEARS_AHEAD = 2

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,199}$")
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:T|$)")
_POSTAL_RE = re.compile(r"^\d{4,5}$")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
# devalue wrappers around reactive state: ["ShallowReactive", index]
_WRAPPERS = frozenset({"Reactive", "ShallowReactive", "Ref", "ShallowRef"})
_CATEGORY_TYPES: dict[str, str] = {
    "market": "medieval",
    "festival": "medieval",
    "tournament": "medieval",
    "banquet": "medieval",
    "viking": "viking",
    "christmas": "christmas",
    "larp": "fantasy",
}
_TYPE_KEYWORDS: dict[str, list[str]] = {
    "christmas": ["weihnacht", "advent", "rauhnacht", "raunacht"],
    "viking": ["wikinger", "viking"],
    "renaissance": ["renaissance"],
    "fantasy": ["fantasy"],
}


class _Payload:
    """Lazy reader for a devalue-encoded Nuxt payload (no recursion, no cycles)."""

    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def get(self, ref: object) -> Any:
        """Return the value stored at *ref*, unwrapping reactive wrappers."""
        for _ in range(4):
            if isinstance(ref, bool) or not isinstance(ref, int):
                return None
            if not 0 <= ref < len(self._values):
                return None  # negative refs encode undefined/null/NaN
            value = self._values[ref]
            if isinstance(value, list) and value and isinstance(value[0], str):
                if value[0] in _WRAPPERS and len(value) == 2:
                    ref = value[1]
                    continue
                return None  # Date, Map, Set, … are not used by event fields
            return value
        return None

    def field(self, obj: object, key: str) -> Any:
        return self.get(obj.get(key)) if isinstance(obj, dict) else None

    def text(self, obj: object, key: str) -> str | None:
        value = self.field(obj, key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
        return None

    def items(self, obj: object, key: str) -> list[Any]:
        value = self.field(obj, key)
        return [self.get(ref) for ref in value] if isinstance(value, list) else []


@dataclass(frozen=True)
class _Date:
    start: date
    end: date
    venue: str | None
    city: str | None
    postal_code: str | None
    region: str | None
    country: str
    latitude: float | None
    longitude: float | None

    @property
    def place(self) -> tuple[str | None, str | None, str]:
        return self.postal_code, self.city, self.country


def _iso_date(value: object) -> date | None:
    m = _ISO_DATE_RE.match(value) if isinstance(value, str) else None
    if m is None:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _coordinate(value: object, limit: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if -limit <= number <= limit else None


def _parse_date(payload: _Payload, entry: object) -> _Date | None:
    if payload.text(entry, "status") == "EventCancelled":
        return None
    start = _iso_date(payload.field(entry, "startDate"))
    if start is None:
        return None
    end_value = payload.field(entry, "endDate")
    end = start if end_value is None else _iso_date(end_value)
    if end is None or end < start:
        return None

    location = payload.field(entry, "location")
    address = payload.field(location, "address")
    city = payload.text(address, "addressLocality")
    postal_code = payload.text(address, "postalCode")
    if postal_code is not None and not _POSTAL_RE.match(postal_code):
        postal_code = None
    if city is None and postal_code is None:
        return None
    country = payload.text(address, "addressCountry") or "DE"
    if not _COUNTRY_RE.match(country):
        country = "DE"
    venue = payload.text(location, "name")
    if venue is not None and venue.casefold() == (city or "").casefold():
        venue = None

    geo = payload.field(location, "geo")
    latitude = _coordinate(payload.field(geo, "latitude"), 90)
    longitude = _coordinate(payload.field(geo, "longitude"), 180)
    if latitude is None or longitude is None:
        latitude = longitude = None
    return _Date(
        start=start,
        end=end,
        venue=venue,
        city=city,
        postal_code=postal_code,
        region=payload.text(address, "addressRegion"),
        country=country,
        latitude=latitude,
        longitude=longitude,
    )


def _merge_days(dates: list[_Date]) -> list[_Date]:
    """Join consecutive or overlapping days at the same place into one range."""
    runs: list[_Date] = []
    latest: dict[tuple[str | None, str | None, str], int] = {}  # place -> run index
    for current in sorted(dates, key=lambda d: (d.start, d.end)):
        index = latest.get(current.place)
        if index is not None and current.start <= runs[index].end + timedelta(days=1):
            if current.end > runs[index].end:
                runs[index] = replace(runs[index], end=current.end)
            continue
        latest[current.place] = len(runs)
        runs.append(current)
    return runs


def _detect_type(category: str | None, text: str) -> str:
    mapped = _CATEGORY_TYPES.get(category or "", "medieval")
    if mapped != "medieval":
        return mapped
    low = text.lower()
    for market_type, keywords in _TYPE_KEYWORDS.items():
        if any(k in low for k in keywords):
            return market_type
    return mapped


def _parse_event(payload: _Payload, event: object) -> list[MarketData]:
    slug = payload.text(event, "slug")
    name = payload.text(event, "title")
    if slug is None or not _SLUG_RE.match(slug) or name is None:
        return []
    category = payload.text(event, "category")
    subgenre = payload.text(event, "subgenre")
    market_type = _detect_type(category, f"{name} {subgenre or ''}")
    source_url = _EVENT_URL.format(slug=slug)

    dates = [d for entry in payload.items(event, "dates") if (d := _parse_date(payload, entry))]
    results: list[MarketData] = []
    for run in _merge_days(dates):
        when = run.start.isoformat()
        if run.end != run.start:
            when += f" – {run.end.isoformat()}"
        place = " ".join(p for p in (run.postal_code, run.city) if p)
        details = [name, category, subgenre, when, run.venue, place, run.region]
        results.append(
            MarketData(
                name=name[:200],
                start_date=run.start,
                end_date=run.end,
                market_type=market_type,
                address=run.venue,
                city=run.city,
                postal_code=run.postal_code,
                country=run.country,
                source_url=source_url,
                confidence_score=0.85,
                original_text=" | ".join(d for d in details if d)[:500],
                latitude=run.latitude,
                longitude=run.longitude,
            )
        )
    return results


def _load_payload(html: str) -> _Payload | None:
    script = BeautifulSoup(html, "lxml").find("script", id="__NUXT_DATA__")
    if not isinstance(script, Tag):
        return None
    try:
        values = json.loads(script.get_text())
    except ValueError:
        return None
    return _Payload(values) if isinstance(values, list) else None


def parse_year_page(html: str) -> list[MarketData] | None:
    """Parse every event of one year page; None when the payload is missing."""
    payload = _load_payload(html)
    if payload is None:
        return None
    data = payload.field(payload.get(0), "data")
    pages = [payload.get(ref) for ref in data.values()] if isinstance(data, dict) else []
    page = next((p for p in pages if isinstance(p, dict) and "events" in p), None)
    results: list[MarketData] = []
    for event in payload.items(page, "events"):
        try:
            results.extend(_parse_event(payload, event))
        except Exception:  # one odd record must not discard the whole page
            logger.debug("EventGilde: skipped malformed event record", exc_info=True)
    return results


@register("eventgilde")
class EventGildeAdapter(AbstractCrawlerAdapter):
    """Scraper for the EventGilde year pages (current and next year)."""

    SOURCE_NAME = "EventGilde"
    BASE_URL = _BASE

    async def crawl(self, client: PoliteHttpClient) -> list[MarketData]:
        settings = get_settings()
        today = _today()
        this_year = today.year
        # The site removes the current year's page in December; the next year's
        # page then also lists the remaining dates of the current year.
        first = this_year + 1 if today.month == 12 else this_year
        years = range(first, this_year + min(YEARS_AHEAD, settings.max_crawl_pages))
        seen: set[tuple[str, date, date]] = set()
        results: list[MarketData] = []
        pages_read = 0
        for year in years:
            url = _YEAR_URL.format(year=year)
            try:
                response = await client.get(url)
                response.raise_for_status()
            except Exception:
                # The current year's page disappears late in the year.
                logger.warning("%s: failed to fetch %s", self.SOURCE_NAME, url)
                continue
            events = parse_year_page(response.text)
            if events is None:
                logger.warning("%s: no event payload on %s", self.SOURCE_NAME, url)
                continue
            pages_read += 1
            kept = 0
            for event in events:
                key = (event.source_url, event.start_date, event.end_date)
                if event.start_date.year < this_year or key in seen:
                    continue
                seen.add(key)
                results.append(event)
                kept += 1
            if len(results) > settings.max_crawl_records:
                raise ValueError("Upstream record count exceeds budget")
            logger.info("%s: %d new events on %s", self.SOURCE_NAME, kept, url)

        if pages_read == 0:
            raise RuntimeError("No EventGilde year page could be read")
        logger.info("%s: scraped %d events total", self.SOURCE_NAME, len(results))
        return results
