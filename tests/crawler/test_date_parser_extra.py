# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
"""Additional edge-case tests for date_parser."""

from datetime import date

import pytest

from ritterradar.crawler.date_parser import parse_date_range, range_start_year


def test_range_spanning_months():
    result = parse_date_range("30. Juli bis 2. August 2026")
    assert result == (date(2026, 7, 30), date(2026, 8, 2))


def test_numeric_range_with_dash():
    result = parse_date_range("30.07.-02.08.2026")
    assert result == (date(2026, 7, 30), date(2026, 8, 2))


def test_single_day_numeric():
    assert parse_date_range("01.05.2027") == (date(2027, 5, 1), date(2027, 5, 1))


def test_returns_none_for_future_nonsense():
    assert parse_date_range("99.13.2026") is None


def test_parse_with_surrounding_whitespace():
    result = parse_date_range("   12. Juli 2026   ")
    assert result == (date(2026, 7, 12), date(2026, 7, 12))


@pytest.mark.parametrize(
    "text",
    [
        "12. bis 14. Foo 2026",  # day range with an unknown month name
        "12. bis 32. Juli 2026",  # day range with an impossible end day
        "30. Februar bis 31. April 2026",  # cross-month range of impossible days
        "31.02.-31.04.2026",  # numeric short range of impossible days
        "31.02.2026 - 01.03.2026",  # full numeric range with an impossible start
        "12. Foo 2026",  # single day with an unknown month name
        "32. Juli 2026",  # single day that does not exist
    ],
)
def test_unparseable_dates_are_rejected_instead_of_guessed(text):
    assert parse_date_range(text) is None


@pytest.mark.parametrize(
    "text,expected",
    [
        # The unknown start month invalidates the range; only the full end date remains.
        ("12. Foo bis 14. Juli 2026", date(2026, 7, 14)),
        ("31. Juni bis 2. Juli 2026", date(2026, 7, 2)),
        ("31.02.-02.03.2026", date(2026, 3, 2)),
    ],
)
def test_invalid_range_start_falls_back_to_the_valid_single_day(text, expected):
    assert parse_date_range(text) == (expected, expected)


@pytest.mark.parametrize(
    "text",
    ["28.12. - 02.01.2027", "28.12.-02.01.2027", "28. Dezember bis 2. Januar 2027"],
)
def test_ranges_crossing_new_year_start_in_the_previous_year(text):
    assert parse_date_range(text) == (date(2026, 12, 28), date(2027, 1, 2))


def test_range_start_year_only_shifts_when_the_start_month_is_later():
    assert range_start_year(12, 1, 2027) == 2026
    assert range_start_year(7, 8, 2027) == 2027
    assert range_start_year(7, 7, 2027) == 2027
    # A full numeric range keeps both written years.
    assert parse_date_range("28.12.2026 - 02.01.2027") == (date(2026, 12, 28), date(2027, 1, 2))
