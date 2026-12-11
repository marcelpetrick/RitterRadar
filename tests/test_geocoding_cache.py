# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
"""Tests for the geocoder cache, rate-limited lookup and result validation."""

import asyncio
from typing import Any

import pytest

import ritterradar.geocoding.nominatim as nominatim
from ritterradar.geocoding.nominatim import GeoResult, _blocking_lookup, _matches_expected_location


def _install_fake_nominatim(monkeypatch, location: object) -> None:
    class FakeNominatim:
        def __init__(self, *, user_agent: str, **kwargs) -> None:
            self.user_agent = user_agent

        def geocode(self, query: object, **kwargs: Any) -> object:
            return location

    monkeypatch.setattr("geopy.geocoders.Nominatim", FakeNominatim)


async def test_geocode_blank_query_returns_none():
    assert await nominatim.geocode("   ", "RitterRadar/test") is None


def test_cache_roundtrip_inserts_and_updates():
    key = "cache roundtrip test"
    assert nominatim._cache_get(key) is None
    nominatim._cache_set(key, GeoResult(1.0, 2.0, "first", False))
    nominatim._cache_set(key, GeoResult(3.0, 4.0, "second", True))
    assert nominatim._cache_get(key) == GeoResult(3.0, 4.0, "second", True)


async def test_geocode_returns_cached_free_form_result_without_lookup(monkeypatch):
    cached = GeoResult(50.0, 8.0, "Cached Town, Deutschland", False)
    nominatim._cache_set("cached free form town", cached)

    async def unexpected_lookup(*args: object, **kwargs: object) -> None:
        raise AssertionError("cached result must not trigger a lookup")

    monkeypatch.setattr(nominatim, "_nominatim_lookup", unexpected_lookup)
    assert await nominatim.geocode("  Cached Free Form Town ", "RitterRadar/test") == cached


async def test_geocode_caches_successful_constrained_lookup(monkeypatch):
    found = GeoResult(54.32, 10.13, "24103 Kiel, Deutschland", False)

    async def fake_lookup(query: object, user_agent: str, **kwargs: object) -> GeoResult:
        return found

    monkeypatch.setattr(nominatim, "_nominatim_lookup", fake_lookup)
    result = await nominatim.geocode(
        "Unique cache test Kiel", "RitterRadar/test", country_code="DE", city="Kiel"
    )
    assert result == found
    key = nominatim._cache_key("Unique cache test Kiel", "DE", None, "Kiel")
    assert nominatim._cache_get(key) == found


async def test_nominatim_lookup_waits_for_rate_limit_and_returns_result(monkeypatch):
    expected = GeoResult(1.0, 2.0, "somewhere", False)
    monkeypatch.setattr(nominatim, "_RATE_LIMIT_SECONDS", 0.01)
    monkeypatch.setattr(nominatim, "_last_request_time", asyncio.get_running_loop().time())
    monkeypatch.setattr(nominatim, "_blocking_lookup", lambda query, ua, **kw: expected)
    assert await nominatim._nominatim_lookup("somewhere", "RitterRadar/test") == expected


async def test_nominatim_lookup_swallows_geocoder_errors(monkeypatch):
    def failing_lookup(query: object, ua: str, **kwargs: object) -> None:
        raise RuntimeError("service unavailable")

    monkeypatch.setattr(nominatim, "_RATE_LIMIT_SECONDS", 0.0)
    monkeypatch.setattr(nominatim, "_blocking_lookup", failing_lookup)
    assert await nominatim._nominatim_lookup("somewhere", "RitterRadar/test") is None


def test_blocking_lookup_returns_none_when_nothing_is_found(monkeypatch):
    _install_fake_nominatim(monkeypatch, None)
    assert _blocking_lookup("Nirgendwo", "RitterRadar/test") is None


def test_blocking_lookup_marks_coarse_results_uncertain(monkeypatch):
    class CountryLocation:
        latitude = 51.0
        longitude = 10.0
        address = "Deutschland"
        importance = 0.9
        raw: dict[str, Any] = {"type": "country"}

    _install_fake_nominatim(monkeypatch, CountryLocation())
    result = _blocking_lookup("Deutschland", "RitterRadar/test")
    assert result == GeoResult(51.0, 10.0, "Deutschland", True)


def test_constrained_match_requires_address_details():
    assert _matches_expected_location({}, None, None) is True
    assert _matches_expected_location({}, "DE", None) is False


async def test_geocode_returns_none_while_offline(monkeypatch):
    from ritterradar.config import Settings

    settings = Settings(_env_file=None, offline=True)
    monkeypatch.setattr(nominatim, "get_settings", lambda: settings)

    async def unexpected_lookup(*args: object, **kwargs: object) -> None:
        raise AssertionError("offline mode must not contact the geocoder")

    monkeypatch.setattr(nominatim, "_nominatim_lookup", unexpected_lookup)
    assert await nominatim.geocode("Kiel", "RitterRadar/test", country_code="DE") is None


async def test_free_form_cache_miss_looks_up_query_and_caches_it(monkeypatch):
    found = GeoResult(53.55, 9.99, "Hamburg, Deutschland", False)
    queries: list[object] = []

    async def fake_lookup(query: object, user_agent: str, **kwargs: object) -> GeoResult:
        queries.append(query)
        return found

    monkeypatch.setattr(nominatim, "_nominatim_lookup", fake_lookup)
    result = await nominatim.geocode("  Free Form Miss Hamburg ", "RitterRadar/test")

    # Without constraints there is no legacy migration and no structured query.
    assert result == found
    assert queries == ["  Free Form Miss Hamburg "]
    assert nominatim._cache_get("free form miss hamburg") == found


async def test_unresolved_lookup_is_not_cached(monkeypatch):
    async def no_result(query: object, user_agent: str, **kwargs: object) -> None:
        return None

    writes: list[object] = []
    monkeypatch.setattr(nominatim, "_nominatim_lookup", no_result)
    monkeypatch.setattr(nominatim, "_cache_set", lambda key, result: writes.append(key))

    assert await nominatim.geocode("Nowhere at all", "RitterRadar/test") is None
    assert writes == []


async def test_postal_code_only_lookup_uses_structured_postal_query(monkeypatch):
    found = GeoResult(54.32, 10.13, "24103, Kiel, Deutschland", True)
    queries: list[object] = []

    async def fake_lookup(query: object, user_agent: str, **kwargs: object) -> GeoResult:
        queries.append(query)
        return found

    monkeypatch.setattr(nominatim, "_cache_get", lambda key: None)
    monkeypatch.setattr(nominatim, "_cache_set", lambda key, result: None)
    monkeypatch.setattr(nominatim, "_nominatim_lookup", fake_lookup)

    result = await nominatim.geocode(
        "24103", "RitterRadar/test", country_code="DE", postal_code=" 24103 "
    )

    assert result == found
    assert queries == [{"postalcode": "24103"}]


def test_expired_cache_entry_is_ignored():
    from datetime import UTC, datetime, timedelta

    from sqlmodel import Session, select

    from ritterradar.config import get_settings
    from ritterradar.database.engine import get_engine
    from ritterradar.models.geocoding_cache import GeocodingCache

    key = "expired cache entry test"
    nominatim._cache_set(key, GeoResult(1.0, 2.0, "stale", False))
    with Session(get_engine()) as session:
        row = session.exec(select(GeocodingCache).where(GeocodingCache.query == key)).one()
        row.cached_at = datetime.now(UTC) - timedelta(days=get_settings().cache_days + 1)
        session.add(row)
        session.commit()

    assert nominatim._cache_get(key) is None


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [
        (float("nan"), 10.0),
        (50.0, float("inf")),
        (90.5, 10.0),
        (-90.5, 10.0),
        (50.0, 180.5),
        (50.0, -180.5),
    ],
)
def test_blocking_lookup_rejects_invalid_coordinates(monkeypatch, latitude, longitude):
    class InvalidLocation:
        address = "Somewhere, Deutschland"
        importance = 0.9
        raw: dict[str, Any] = {"type": "city"}

        def __init__(self) -> None:
            self.latitude = latitude
            self.longitude = longitude

    _install_fake_nominatim(monkeypatch, InvalidLocation())
    assert _blocking_lookup("Somewhere", "RitterRadar/test") is None


def test_postal_match_without_country_constraint():
    raw = {"address": {"country_code": "at", "postcode": "55 444"}}
    assert _matches_expected_location(raw, None, "55444") is True
    assert _matches_expected_location(raw, None, "55445") is False
    assert _matches_expected_location(raw, None, None) is True


async def test_cache_only_geocode_never_looks_up(monkeypatch):
    async def unexpected_lookup(*args: object, **kwargs: object) -> None:
        raise AssertionError("cache-only geocoding must not query Nominatim")

    monkeypatch.setattr(nominatim, "_nominatim_lookup", unexpected_lookup)
    cached = GeoResult(49.0, 9.0, "Cache Only Town, Deutschland", False)
    key = nominatim._cache_key("cache only town", "DE", None, "Cache Only Town")
    nominatim._cache_set(key, cached)
    assert (
        await nominatim.geocode(
            "cache only town",
            "RitterRadar/test",
            country_code="DE",
            city="Cache Only Town",
            allow_network=False,
        )
        == cached
    )
    assert (
        await nominatim.geocode(
            "uncached cache only town", "RitterRadar/test", country_code="DE", allow_network=False
        )
        is None
    )
