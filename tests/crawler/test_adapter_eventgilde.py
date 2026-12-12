# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the eventgilde.com adapter (offline Nuxt payload fixtures)."""

import json
from datetime import date
from pathlib import Path

import pytest

from ritterradar.config import Settings
from ritterradar.crawler.adapters import eventgilde
from ritterradar.crawler.adapters.eventgilde import (
    EventGildeAdapter,
    _Payload,
    parse_year_page,
)
from ritterradar.crawler.base_adapter import validate_market
from ritterradar.crawler.registry import get_adapter
from ritterradar.market_identity import has_stable_event_url
from tests.crawler.fake_client import FakeClient
from tests.crawler.nuxt_payload import event, nuxt_payload, when, year_page

_FIXTURE = Path(__file__).parent / "fixtures" / "eventgilde_2027.html"
_EVENT = "https://www.eventgilde.com/event"
Y = date.today().year


@pytest.fixture(autouse=True)
def _mid_year(monkeypatch):
    # Pin "today" to June so both year pages are fetched whatever the real date.
    monkeypatch.setattr(eventgilde, "_today", lambda: date(Y, 6, 15))


def _url(year: int) -> str:
    return f"https://www.eventgilde.com/mittelaltermaerkte/{year}"


@pytest.fixture(scope="module")
def fixture_events():
    events = parse_year_page(_FIXTURE.read_text(encoding="utf-8"))
    assert events is not None
    return {(e.source_url.rsplit("/", 1)[1], e.start_date): e for e in events}


def test_fixture_yields_only_well_formed_events(fixture_events):
    assert sorted(slug for slug, _ in fixture_events) == [
        "akademie-der-sterne",
        "akademie-der-sterne",
        "burgfest-musterburg",
        "lichterglanz-am-kloster",
        "tafelrunde-der-ritter",
        "turnier-zu-ross",
        "wintertreffen-der-nordleute",
    ]
    for item in fixture_events.values():
        assert validate_market(item) == item


def test_daily_entries_merge_into_one_multi_day_event(fixture_events):
    fest = fixture_events[("burgfest-musterburg", date(2027, 5, 29))]
    assert (fest.name, fest.start_date, fest.end_date) == (
        "Burgfest Musterburg 2027",
        date(2027, 5, 29),
        date(2027, 5, 30),
    )
    assert (fest.postal_code, fest.city, fest.address, fest.country) == (
        "12345",
        "Musterstadt",
        "Burghof",
        "DE",
    )
    assert (fest.latitude, fest.longitude) == (50.1, 8.6)
    assert fest.market_type == "medieval"
    assert fest.confidence_score == 0.85
    assert fest.source_url == f"{_EVENT}/burgfest-musterburg"
    assert "Hessen" in fest.original_text


def test_explicit_end_date_and_missing_postcode(fixture_events):
    viking = fixture_events[("wintertreffen-der-nordleute", date(2027, 1, 8))]
    assert viking.end_date == date(2027, 1, 10)
    assert (viking.postal_code, viking.city, viking.address) == (None, "Nordheim", None)
    assert (viking.latitude, viking.longitude) == (None, None)
    assert viking.market_type == "viking"


def test_disjoint_dates_stay_separate_events_with_one_url(fixture_events):
    first = fixture_events[("akademie-der-sterne", date(2027, 3, 12))]
    second = fixture_events[("akademie-der-sterne", date(2027, 9, 17))]
    assert (first.end_date, second.end_date) == (date(2027, 3, 14), date(2027, 9, 19))
    assert first.source_url == second.source_url == f"{_EVENT}/akademie-der-sterne"
    assert first.market_type == "fantasy"


def test_cancelled_day_is_dropped_and_title_sets_christmas(fixture_events):
    fest = fixture_events[("lichterglanz-am-kloster", date(2026, 12, 19))]
    assert fest.end_date == date(2026, 12, 20)
    assert fest.market_type == "christmas"
    assert not any(start == date(2026, 12, 26) for _, start in fixture_events)


def test_foreign_country_and_invalid_postcode(fixture_events):
    turnier = fixture_events[("turnier-zu-ross", date(2027, 7, 3))]
    assert (turnier.country, turnier.postal_code, turnier.city) == ("AT", "3242", "Plankenstein")
    tafel = fixture_events[("tafelrunde-der-ritter", date(2027, 2, 13))]
    assert (tafel.postal_code, tafel.city, tafel.market_type) == (None, "Musterstadt", "medieval")


@pytest.mark.parametrize(
    ("category", "title", "subgenre", "expected"),
    [
        ("market", "Burgmarkt", None, "medieval"),
        ("festival", "Renaissance-Fest", None, "renaissance"),
        ("tournament", "Ritterturnier", None, "medieval"),
        ("banquet", "Wikinger-Gelage", None, "viking"),
        ("festival", "Sommerfest", "Fantasy", "fantasy"),
        ("larp", "Abenteuer", None, "fantasy"),
        ("viking", "Nordmannentreffen", None, "viking"),
        ("christmas", "Wintermarkt", None, "christmas"),
        ("neu", "Adventsmarkt", None, "christmas"),
        (None, "Burgfest", None, "medieval"),
    ],
)
def test_category_mapping(category, title, subgenre, expected):
    page = year_page([event("e", title, category, [when("2027-06-01")], subgenre)], 2027)
    (item,) = parse_year_page(page) or []
    assert item.market_type == expected


@pytest.mark.parametrize(
    "entry",
    [when("2027-02-30"), when("2027-06-02", "später")],
    ids=["impossible-date", "bad-end"],
)
def test_malformed_dates_drop_the_entry(entry):
    assert parse_year_page(year_page([event("e", "Markt", "market", [entry])], 2027)) == []


@pytest.mark.parametrize(
    "entry",
    [
        when("2027-06-02", geo={"latitude": True, "longitude": 8.0}),
        when("2027-06-02", geo={"latitude": 91.0, "longitude": 8.0}),
        when("2027-06-02", country="Deutschland"),
    ],
    ids=["bool-geo", "geo-range", "country-name"],
)
def test_malformed_fields_drop_only_that_field(entry):
    (item,) = parse_year_page(year_page([event("e", "Markt", "market", [entry])], 2027)) or []
    assert (item.start_date, item.latitude, item.longitude, item.country) == (
        date(2027, 6, 2),
        None,
        None,
        "DE",
    )


def test_overlapping_days_and_other_places_merge_correctly():
    dates = [
        when("2027-06-01", "2027-06-05"),
        when("2027-06-02"),  # inside the first range
        when("2027-06-03", city="Anderswo", postal_code="99999"),
        when("2027-06-06", venue="Musterstadt", city="Musterstadt"),
    ]
    results = parse_year_page(year_page([event("e", "Markt", "market", dates)], 2027)) or []
    assert [(r.start_date, r.end_date, r.city, r.address) for r in results] == [
        (date(2027, 6, 1), date(2027, 6, 6), "Musterstadt", "Burghof"),
        (date(2027, 6, 3), date(2027, 6, 3), "Anderswo", "Burghof"),
    ]


def test_one_failing_record_does_not_discard_the_page(monkeypatch):
    original = eventgilde._parse_event

    def flaky(payload, record):
        if payload.text(record, "slug") == "kaputt":
            raise RuntimeError("unexpected record")
        return original(payload, record)

    monkeypatch.setattr(eventgilde, "_parse_event", flaky)
    page = year_page(
        [
            event("kaputt", "Kaputt", "market", [when("2027-06-01")]),
            event("heil", "Heil", "market", [when("2027-06-01")]),
        ],
        2027,
    )
    assert [r.name for r in parse_year_page(page) or []] == ["Heil"]


@pytest.mark.parametrize(
    "html",
    [
        "<html><body>Seite nicht gefunden</body></html>",
        '<script id="__NUXT_DATA__">{kaputt</script>',
        '<script id="__NUXT_DATA__">{"data": 1}</script>',
    ],
    ids=["no-payload", "invalid-json", "not-a-list"],
)
def test_missing_or_broken_payload(html):
    assert parse_year_page(html) is None


def test_payload_without_event_list_is_empty():
    html = '<script id="__NUXT_DATA__">' + json.dumps([{"data": 1}, {}]) + "</script>"
    assert parse_year_page(html) == []


def test_payload_reader_rejects_odd_references():
    values = nuxt_payload([], 2027)
    loop = len(values)
    values += [["Ref", loop + 1], ["Ref", loop], ["Date", "2027-01-01"]]
    payload = _Payload(values)
    assert payload.get(-1) is None
    assert payload.get(True) is None
    assert payload.get(len(values) + 5) is None
    assert payload.get(loop) is None  # reference cycle
    assert payload.get(loop + 2) is None  # unsupported devalue type
    assert payload.field("no dict", "data") is None
    assert payload.items({}, "events") == []


async def test_crawl_reads_current_and_next_year_and_dedupes():
    shared = event(
        "jahreswechsel", "Silvestermarkt", "market", [when(f"{Y}-12-30", f"{Y + 1}-01-01")]
    )
    past = event("vorjahr", "Vorjahresmarkt", "market", [when(f"{Y - 1}-08-01")])
    current = year_page(
        [shared, past, event("a", "Sommermarkt", "market", [when(f"{Y}-07-04")])], Y
    )
    upcoming = year_page(
        [shared, event("b", "Frühlingsfest", "festival", [when(f"{Y + 1}-04-10")])], Y + 1
    )
    client = FakeClient({_url(Y): current, _url(Y + 1): upcoming})

    results = await EventGildeAdapter().crawl(client)  # type: ignore[arg-type]

    assert client.requested == [_url(Y), _url(Y + 1)]
    assert [(r.name, r.start_date) for r in results] == [
        ("Silvestermarkt", date(Y, 12, 30)),
        ("Sommermarkt", date(Y, 7, 4)),
        ("Frühlingsfest", date(Y + 1, 4, 10)),
    ]


async def test_crawl_tolerates_a_missing_year_page():
    upcoming = year_page([event("b", "Frühlingsfest", "festival", [when(f"{Y + 1}-04-10")])], Y + 1)
    client = FakeClient({_url(Y): "<html>ohne Daten</html>", _url(Y + 1): upcoming})
    results = await EventGildeAdapter().crawl(client)  # type: ignore[arg-type]
    assert [r.name for r in results] == ["Frühlingsfest"]
    only_404 = FakeClient({_url(Y + 1): upcoming})
    assert len(await EventGildeAdapter().crawl(only_404)) == 1  # type: ignore[arg-type]


async def test_crawl_fails_when_no_year_page_is_readable():
    with pytest.raises(RuntimeError, match="No EventGilde year page"):
        await EventGildeAdapter().crawl(FakeClient({_url(Y): ConnectionError("down")}))  # type: ignore[arg-type]


async def test_crawl_enforces_page_and_record_budgets(monkeypatch):
    page = year_page(
        [event(f"e{i}", "Markt", "market", [when(f"{Y + 1}-06-0{i}")]) for i in (1, 2)], Y + 1
    )
    client = FakeClient({_url(Y): page, _url(Y + 1): page})
    monkeypatch.setattr(
        eventgilde, "get_settings", lambda: Settings(_env_file=None, max_crawl_pages=1)
    )
    await EventGildeAdapter().crawl(client)  # type: ignore[arg-type]
    assert client.requested == [_url(Y)]
    monkeypatch.setattr(
        eventgilde, "get_settings", lambda: Settings(_env_file=None, max_crawl_records=1)
    )
    with pytest.raises(ValueError, match="record count exceeds budget"):
        await EventGildeAdapter().crawl(client)  # type: ignore[arg-type]


def test_adapter_is_registered():
    assert isinstance(get_adapter("eventgilde"), EventGildeAdapter)


@pytest.mark.parametrize(
    ("source", "url", "stable"),
    [
        ("EventGilde", f"{_EVENT}/burgfest-musterburg", True),
        ("EventGilde", "https://eventgilde.com/event/burgfest-musterburg/", True),
        ("EventGilde", "https://www.eventgilde.com/mittelaltermaerkte/2027", False),
        ("EventGilde", f"{_EVENT}/burgfest/extra", False),
        ("EventGilde", "https://example.com/event/burgfest", False),
        ("Fyndling.de", f"{_EVENT}/burgfest-musterburg", False),
        ("Taterman.at", "https://www.taterman.at/termin/burgfest/", True),
    ],
)
def test_event_pages_are_stable_identities(source, url, stable):
    assert has_stable_event_url(source, url) is stable


async def test_december_crawl_reads_only_the_next_year_page(monkeypatch):
    monkeypatch.setattr(eventgilde, "_today", lambda: date(Y, 12, 12))
    page = year_page(
        [event("winter", "Wintermarkt", "market", [when(f"{Y}-12-20T11:00:00+01:00")])], Y + 1
    )
    client = FakeClient({_url(Y + 1): page})

    results = await eventgilde.EventGildeAdapter().crawl(client)  # type: ignore[arg-type]

    assert [r.start_date for r in results] == [date(Y, 12, 20)]
    assert _url(Y) not in client.requested
    assert eventgilde._today() == date(Y, 12, 12)


def test_today_defaults_to_the_real_date(monkeypatch):
    monkeypatch.undo()
    assert eventgilde._today() == date.today()
