# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
"""Tests for base adapter, registry, and a simple generic adapter stub."""

from datetime import date

import pytest

from ritterradar.crawler.base_adapter import AbstractCrawlerAdapter, MarketData, validate_market
from ritterradar.crawler.registry import get_adapter, list_adapters


def test_market_data_defaults():
    m = MarketData(
        name="Test",
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 3),
    )
    assert m.market_type == "medieval"
    assert m.country == "DE"
    assert m.confidence_score == 1.0
    assert m.tags == []


def test_registry_lists_all_adapters():
    adapters = list_adapters()
    assert "generic_table" in adapters
    assert "spectaculum" in adapters
    assert "eventgilde" in adapters
    assert "fyndling" in adapters
    # Adapters for sites that went offline were removed.
    removed = {"mittelalterfeste", "schwerttanz", "ritterschaft", "mittelaltermarkt"}
    assert not removed & set(adapters)
    assert "mittelaltermarkt_info" in adapters


def test_registry_get_adapter_unknown():
    with pytest.raises(KeyError):
        get_adapter("nonexistent_adapter_xyz")


def test_registry_get_adapter_returns_instance():
    adapter = get_adapter("generic_table")
    assert hasattr(adapter, "crawl")


def _valid(**overrides) -> MarketData:
    values = {
        "name": "Validation market",
        "start_date": date(2031, 7, 1),
        "end_date": date(2031, 7, 2),
        "source_url": "https://example.com/validation",
    }
    values.update(overrides)
    return MarketData(**values)


def test_validate_market_accepts_complete_record():
    market = validate_market(_valid(latitude=50.0, longitude=8.0, city="Mainz"))
    assert (market.latitude, market.longitude, market.city) == (50.0, 8.0, "Mainz")


def test_validate_market_rejects_unsafe_source_url():
    with pytest.raises(ValueError, match="source URL"):
        validate_market(_valid(source_url="javascript:alert(1)"))


@pytest.mark.parametrize("coordinates", [{"latitude": 50.0}, {"longitude": 8.0}])
def test_validate_market_rejects_half_coordinates(coordinates):
    with pytest.raises(ValueError, match="Incomplete event coordinates"):
        validate_market(_valid(**coordinates))


@pytest.mark.parametrize("field_name", ["address", "city", "program_text", "original_text"])
def test_validate_market_rejects_oversized_text_fields(field_name):
    with pytest.raises(ValueError, match="oversized"):
        validate_market(_valid(**{field_name: "x" * 10001}))


def test_validate_market_accepts_text_at_size_limit():
    assert validate_market(_valid(program_text="x" * 10000)).program_text == "x" * 10000


async def test_abstract_adapter_requires_crawl_and_base_body_is_empty():
    with pytest.raises(TypeError):
        AbstractCrawlerAdapter()  # type: ignore[abstract]

    class Delegating(AbstractCrawlerAdapter):
        async def crawl(self, client):  # type: ignore[no-untyped-def]
            return await super().crawl(client)

    assert await Delegating().crawl(None) is None  # type: ignore[arg-type]
