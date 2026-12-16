#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Import a dashboard into a local test Grafana with basic auth.

Usage: uv run python -m tools.import_local github-runners-dashboard.json [--grafana URL]
"""

import argparse
import base64
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dashboard", type=Path)
    parser.add_argument("--grafana", default="http://127.0.0.1:19505")
    parser.add_argument("--user", default="admin")
    parser.add_argument("--password", default="admin")
    args = parser.parse_args(argv)
    dashboard = json.loads(args.dashboard.read_text(encoding="utf-8"))
    body = json.dumps({"dashboard": {**dashboard, "id": None}, "overwrite": True}).encode()
    token = base64.b64encode(f"{args.user}:{args.password}".encode()).decode()
    base = args.grafana.rstrip("/")
    request = urllib.request.Request(
        f"{base}/api/dashboards/db",
        data=body,
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            print(base + json.load(response)["url"])
    except urllib.error.HTTPError as error:
        with error:
            print(f"import failed: {error.code} {error.read().decode('utf-8', 'replace')}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"import failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
