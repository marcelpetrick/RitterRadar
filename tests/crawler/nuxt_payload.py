# SPDX-License-Identifier: GPL-3.0-or-later
"""Build Nuxt ``__NUXT_DATA__`` pages (devalue format) for offline adapter tests."""

import json
from typing import Any

#: Encodes as devalue's "undefined" (-1), as Nuxt does for absent fields.
UNDEFINED = object()


class _Encoder:
    def __init__(self) -> None:
        self.values: list[Any] = []
        self._strings: dict[str, int] = {}

    def encode(self, value: Any) -> int:
        if value is UNDEFINED:
            return -1
        if isinstance(value, str) and value in self._strings:
            return self._strings[value]  # devalue stores repeated strings once
        index = len(self.values)
        self.values.append(None)
        if isinstance(value, dict):
            self.values[index] = {key: self.encode(item) for key, item in value.items()}
        elif isinstance(value, list):
            self.values[index] = [self.encode(item) for item in value]
        else:
            self.values[index] = value
            if isinstance(value, str):
                self._strings[value] = index
        return index


def nuxt_payload(events: list[Any], year: int) -> list[Any]:
    """Return the flat devalue array of a year page listing *events*."""
    encoder = _Encoder()
    encoder.values.append(["ShallowReactive", 1])
    encoder.values.append(None)
    root = {
        "data": {f"jahr-events-{year}": {"events": events, "monatsSeiten": []}},
        "state": {},
        "serverRendered": True,
        "path": f"/mittelaltermaerkte/{year}",
    }
    encoder.values[1] = {key: encoder.encode(value) for key, value in root.items()}
    data_ref = encoder.values[1]["data"]
    # Nuxt wraps its async-data store as ShallowReactive, too.
    encoder.values.append(["ShallowReactive", data_ref])
    encoder.values[1]["data"] = len(encoder.values) - 1
    return encoder.values


def year_page(events: list[Any], year: int) -> str:
    """Return a minimal EventGilde year page embedding *events*."""
    payload = json.dumps(nuxt_payload(events, year), ensure_ascii=False)
    return (
        f'<!DOCTYPE html><html lang="de"><head><title>Mittelaltermärkte {year}</title></head>'
        '<body><div id="__nuxt"></div>'
        '<script type="application/json" data-nuxt-data="nuxt-app" data-ssr="true"'
        f' id="__NUXT_DATA__">{payload}</script></body></html>'
    )


def event(
    slug: str,
    title: str,
    category: str,
    dates: list[Any],
    subgenre: str | None = None,
) -> dict[str, Any]:
    return {
        "slug": slug,
        "title": title,
        "category": category,
        "subgenre": subgenre,
        "image": {"src": "/img/placeholder/01.jpg", "alt": title, "copyright": ""},
        "isAccessibleForFree": False,
        "dates": dates,
    }


def when(
    start: str,
    end: Any = UNDEFINED,
    *,
    city: str | None = "Musterstadt",
    postal_code: str | None = "12345",
    region: str | None = "Hessen",
    venue: str | None = "Burghof",
    geo: Any = None,
    status: str = "EventScheduled",
    country: Any = UNDEFINED,
) -> dict[str, Any]:
    address: dict[str, Any] = {
        "addressLocality": city,
        "postalCode": postal_code,
        "addressRegion": region,
        "addressRegionCode": None,
    }
    if country is not UNDEFINED:
        address["addressCountry"] = country
    return {
        "id": start[:10],
        "status": status,
        "startDate": start,
        "endDate": end,
        "offers": UNDEFINED,
        "location": {"name": venue, "address": address, "geo": geo},
    }
