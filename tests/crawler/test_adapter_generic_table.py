# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline fixture tests for the generic_table fallback adapter."""

from datetime import date

import pytest

from ritterradar.crawler.adapters import generic_table
from tests.crawler.fake_client import FakeClient

Y = date.today().year


async def test_generic_table_extracts_rows_from_tables():
    url = "https://kalender.example/termine"
    page = f"""
      <table>
        <tr><th>Datum</th><th>Name</th><th>Ort</th></tr>
        <tr><td>12.07.{Y} - 14.07.{Y}</td><td>Burgfest</td><td>84489 Burghausen</td></tr>
        <tr><td>01.08.{Y}</td><td>Sommermarkt</td><td>Treffpunkt 84529</td></tr>
        <tr><td>nur eine Zelle</td></tr>
        <tr><td>Name ohne Datum</td><td>Ort</td></tr>
      </table>
    """
    adapter = generic_table.GenericTableAdapter(url=url, source_name="Beispielkalender")
    results = await adapter.crawl(FakeClient({url: page}))  # type: ignore[arg-type]

    assert [(r.name, r.postal_code, r.city) for r in results] == [
        ("Burgfest", "84489", "Burghausen"),
        ("Sommermarkt", "84529", None),
    ]
    assert results[0].end_date == date(Y, 7, 14)
    assert all(r.source_url == url and r.confidence_score == 0.6 for r in results)


async def test_generic_table_without_url_or_on_error_returns_nothing():
    assert await generic_table.GenericTableAdapter().crawl(FakeClient({})) == []  # type: ignore[arg-type]
    adapter = generic_table.GenericTableAdapter(url="https://down.example/")
    with pytest.raises(RuntimeError):
        await adapter.crawl(FakeClient({}))  # type: ignore[arg-type]


async def test_generic_table_ignores_extra_cells_and_keeps_postal_less_locations():
    url = "https://kalender.example/termine"
    page = f"""
      <table>
        <tr><th>Datum</th><th>Name</th><th>Ort</th></tr>
        <tr><td>01.08.{Y}</td><td>Burgfest</td><td>Kiel</td><td>xy</td><td>Zusatzinfo</td></tr>
        <tr><td>02.08.{Y}</td><td>Lagerleben</td></tr>
      </table>
    """
    adapter = generic_table.GenericTableAdapter(url=url)
    results = await adapter.crawl(FakeClient({url: page}))  # type: ignore[arg-type]

    assert [(r.name, r.postal_code, r.city) for r in results] == [
        ("Burgfest", None, None),
        ("Lagerleben", None, None),
    ]
    assert results[0].original_text == f"01.08.{Y} | Burgfest | Kiel | xy | Zusatzinfo"
