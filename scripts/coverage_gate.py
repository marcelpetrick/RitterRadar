#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Fail unless line and branch coverage each reach the required minimum.

pytest-cov's --cov-fail-under checks one combined percentage when branch
measurement is enabled. This gate reads the JSON report written by pytest
(coverage.json) and enforces both ratios independently.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

MINIMUM = 99.0


def main(report: Path = Path("coverage.json")) -> int:
    totals = json.loads(report.read_text(encoding="utf-8"))["totals"]
    line = 100 * totals["covered_lines"] / totals["num_statements"]
    branch = 100 * totals["covered_branches"] / totals["num_branches"]
    print(
        f"Line coverage:   {line:.2f}% ({totals['covered_lines']}/{totals['num_statements']})\n"
        f"Branch coverage: {branch:.2f}% ({totals['covered_branches']}/{totals['num_branches']})"
    )
    if line < MINIMUM or branch < MINIMUM:
        print(f"Line and branch coverage must each be at least {MINIMUM:.0f}%.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
