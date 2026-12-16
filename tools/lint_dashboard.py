#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Static checks on a built dashboard JSON.

Usage: uv run python -m tools.lint_dashboard github-runners-dashboard.json

Errors: duplicate panel ids, panels that overlap or leave the 24-column grid, a data source other than the
``$datasource`` variable, and a query that names a metric the exporter does not publish.
"""

import json
import re
import sys
from pathlib import Path

from prometheus_client import CollectorRegistry

from github_runners_exporter.metrics import History, SnapshotCollector
from github_runners_exporter.model import Snapshot

DATASOURCE = {"type": "prometheus", "uid": "${datasource}"}
METRIC = r"\bgithub_[a-z_]+(?=[{\[)\s]|$)"
SUFFIXES = {"counter": ("_total",), "histogram": ("_bucket", "_sum", "_count")}


def exported_metrics() -> set[str]:
    registry = CollectorRegistry()
    History(registry)
    registry.register(SnapshotCollector(Snapshot))
    names: set[str] = set()
    for family in registry.collect():
        names.update(family.name + suffix for suffix in SUFFIXES.get(family.type, ("",)))
    return names


def lint(dashboard: dict) -> list[str]:
    errors: list[str] = []
    known = exported_metrics()
    seen_ids: set[int] = set()
    taken: dict[tuple[int, int], str] = {}
    for panel in dashboard["panels"]:
        title = panel["title"]
        if panel["id"] in seen_ids:
            errors.append(f"{title}: duplicate panel id {panel['id']}")
        seen_ids.add(panel["id"])
        position = panel["gridPos"]
        if position["x"] < 0 or position["x"] + position["w"] > 24:
            errors.append(f"{title}: outside the 24 columns")
        cells = {
            (x, y)
            for x in range(position["x"], position["x"] + position["w"])
            for y in range(position["y"], position["y"] + position["h"])
        }
        errors.extend(f"{title}: overlaps {other}" for other in sorted({taken[cell] for cell in cells & taken.keys()}))
        taken.update(dict.fromkeys(cells, title))
        if panel["type"] == "row":
            continue
        sources = [panel["datasource"], *(t["datasource"] for t in panel["targets"])]
        errors.extend(f"{title}: data source is not $datasource" for source in sources if source != DATASOURCE)
        names = [name for t in panel["targets"] for name in re.findall(METRIC, t["expr"])]
        errors.extend(f"{title}: unknown metric {name}" for name in names if name not in known)
    return errors


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print("usage: lint_dashboard.py DASHBOARD.json", file=sys.stderr)
        return 2
    errors = lint(json.loads(Path(arguments[0]).read_text(encoding="utf-8")))
    for error in errors:
        print(f"ERROR: {error}")
    return 1 if errors else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
