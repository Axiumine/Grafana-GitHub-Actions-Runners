#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Run every query of a dashboard against Prometheus and say which return data.

Usage: uv run python -m tools.check_queries github-runners-dashboard.json [--prom URL] [--strict]

Exits non-zero when a query fails, and with --strict also when one returns nothing.
"""

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VARIABLES = {
    "$__rate_interval": "5m",
    "$__interval": "1h",
    "$__range": "24h",
    "$owner": ".*",
    "$repo": ".*",
    "$runner": ".*",
}


def substitute(expr: str) -> str:
    for name, value in VARIABLES.items():
        expr = expr.replace(name, value)
    return expr


def query(prometheus: str, expr: str) -> list:
    url = f"{prometheus}/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return json.load(response)["data"]["result"]
    except urllib.error.HTTPError as error:
        with error:
            raise ValueError(error.read().decode("utf-8", "replace")) from None
    except OSError as error:
        raise ValueError(str(error)) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dashboard", type=Path)
    parser.add_argument("--prom", default="http://127.0.0.1:19504")
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args(argv)
    failed = 0
    for panel in json.loads(args.dashboard.read_text(encoding="utf-8"))["panels"]:
        for target in panel.get("targets", ()):
            label = f"{panel['title']} [{target['refId']}]"
            try:
                result = query(args.prom.rstrip("/"), substitute(target["expr"]))
            except ValueError as error:
                print(f"ERROR {label}: {error}")
                failed += 1
                continue
            print(f"{'OK   ' if result else 'EMPTY'} {label}: {len(result)} series")
            failed += args.strict and not result
    return 1 if failed else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
