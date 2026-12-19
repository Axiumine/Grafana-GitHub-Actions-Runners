#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Build axirunners-dashboard.json. Edit this file, not the JSON.

Usage: uv run build_dashboard.py [--out PATH]
"""

import argparse
import json
import sys
from pathlib import Path

OUTPUT = Path(__file__).resolve().parent / "axirunners-dashboard.json"
DATASOURCE = {"type": "prometheus", "uid": "${datasource}"}

# Filters. Runner labels apply to what a runner has done; a waiting job has no runner yet.
OWNER = 'owner=~"$owner"'
JOBS = f'{OWNER},repo=~"$repo"'
RUNNERS = f'{OWNER},runner=~"$runner"'
RAN = f'{JOBS},runner=~"$runner"'

PENDING = f"github_job_pending_since_seconds{{{JOBS}}}"
RUNNING = f'github_job_running_since_seconds{{{JOBS},runner=~"$runner"}}'
ONLINE = f"github_runner_online{{{RUNNERS}}}"
BUSY = f"github_runner_busy{{{RUNNERS}}}"
#: 0 offline, 1 idle, 2 busy
STATE = f"{ONLINE} * (1 + {BUSY})"

# One colour per reason, in the alphabetical order the series stack in (checked for colour-blind separation).
REASONS = {
    "concurrency": ("Concurrency limit", "#e24d8b"),
    "github_hosted": ("GitHub-hosted queue", "#0aac23"),
    "idle_runner_available": ("Idle runner available", "#9887ef"),
    "no_jobs": ("No jobs yet", "#8e8e8e"),
    "no_runner": ("No runner matches", "#eb6263"),
    "runners_busy": ("Runners busy", "#338ced"),
    "runners_offline": ("Runners offline", "#e76624"),
    "waiting_approval": ("Waiting for approval", "#00a888"),
}
CONCLUSIONS = {
    "success": "#0aac23",
    "failure": "#eb6263",
    "cancelled": "#8e8e8e",
    "timed_out": "#e76624",
}
STATES = {0: ("Offline", "#eb6263"), 1: ("Idle", "#5f6670"), 2: ("Busy", "#338ced")}
BLUE, RED, GRAY = "#338ced", "#eb6263", "#8e8e8e"


def target(expr: str, legend: str = "", instant: bool = False, table: bool = False, ref: str = "A") -> dict:
    query = {"datasource": DATASOURCE, "expr": expr, "refId": ref, "editorMode": "code"}
    query["range"], query["instant"] = not instant, instant
    if legend:
        query["legendFormat"] = legend
    if table:
        query["format"] = "table"
    return query


def thresholds(*steps: tuple[float | None, str]) -> dict:
    return {"mode": "absolute", "steps": [{"value": value, "color": color} for value, color in steps]}


def mappings(values: dict) -> list[dict]:
    """``{value: (text, colour)}`` as Grafana value mappings."""
    options = {
        str(k): {"text": text, "color": color, "index": i} for i, (k, (text, color)) in enumerate(values.items())
    }
    return [{"type": "value", "options": options}]


def override(name: str, *properties: tuple[str, object]) -> dict:
    return {
        "matcher": {"id": "byName", "options": name},
        "properties": [{"id": key, "value": value} for key, value in properties],
    }


def fixed(color: str) -> tuple[str, object]:
    return ("color", {"mode": "fixed", "fixedColor": color})


def panel(kind: str, title: str, targets: list[dict], description: str = "", **values) -> dict:
    return {
        "type": kind,
        "title": title,
        "description": description,
        "datasource": DATASOURCE,
        "targets": targets,
        "fieldConfig": {"defaults": values.pop("defaults", {}), "overrides": values.pop("overrides", [])},
        **values,
    }


def stat(title: str, expr: str, steps: dict, unit: str = "none", description: str = "", **defaults) -> dict:
    return panel(
        "stat",
        title,
        [target(expr, instant=True)],
        description,
        defaults={"unit": unit, "thresholds": steps, "color": {"mode": "thresholds"}, **defaults},
        options={
            "colorMode": "value",
            "graphMode": "none",
            "justifyMode": "center",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "textMode": "value",
        },
    )


def timeseries(
    title: str, targets: list[dict], unit: str, description: str = "", stack: bool = False, bars: bool = False, **values
) -> dict:
    custom = {
        "drawStyle": "bars" if bars else "line",
        "lineWidth": 1 if bars else 2,
        "fillOpacity": 80 if bars else 25 if stack else 0,
        "showPoints": "never",
        "spanNulls": False,
        "stacking": {"group": "A", "mode": "normal" if stack else "none"},
    }
    defaults = {"unit": unit, "custom": custom, "min": 0, "color": {"mode": "palette-classic-by-name"}}
    return panel(
        "timeseries",
        title,
        targets,
        description,
        defaults=defaults,
        options={
            "legend": {"displayMode": "list", "placement": "bottom"},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
        **values,
    )


def bars(title: str, expr: str, legend: str, unit: str, description: str = "", color: str = BLUE) -> dict:
    return panel(
        "bargauge",
        title,
        [target(expr, legend, instant=True)],
        description,
        defaults={"unit": unit, "min": 0, "color": {"mode": "fixed", "fixedColor": color}},
        options={
            "displayMode": "basic",
            "orientation": "horizontal",
            "showUnfilled": False,
            "valueMode": "text",
            "text": {"titleSize": 13, "valueSize": 14},
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        },
    )


def table(
    title: str, targets: list[dict], transformations: list, overrides: list, sort: str, description: str = ""
) -> dict:
    return panel(
        "table",
        title,
        targets,
        description,
        defaults={"custom": {"filterable": True, "minWidth": 70}},
        overrides=overrides,
        transformations=transformations,
        options={"showHeader": True, "cellHeight": "sm", "sortBy": [{"displayName": sort, "desc": True}]},
    )


def organize(columns: dict[str, str], hidden: tuple[str, ...]) -> dict:
    """Rename and order the columns (``{label: heading}``) and drop the others."""
    return {
        "id": "organize",
        "options": {
            "excludeByName": dict.fromkeys(hidden, True),
            "indexByName": {name: i for i, name in enumerate(columns)},
            "renameByName": columns,
        },
    }


def link_column() -> dict:
    return override(
        "Link",
        ("mappings", [{"type": "regex", "options": {"pattern": ".+", "result": {"text": "open ↗", "index": 0}}}]),
        ("links", [{"title": "Open on GitHub", "url": "${__value.raw}", "targetBlank": True}]),
        ("custom.width", 80),
        ("custom.filterable", False),
    )


# -- panels -------------------------------------------------------------------------------------------------------


def now_tiles() -> list[dict]:
    count = "count({}) or vector(0)"
    calm, warn = thresholds((None, "text")), thresholds((None, "text"), (1, RED))
    return [
        stat(
            "Exporter",
            f"min(github_exporter_up{{{OWNER}}})",
            thresholds((None, RED), (1, "green")),
            description="DOWN means the numbers on this page are old.",
            mappings=mappings({0: ("DOWN", RED), 1: ("UP", "green")}),
            noValue="DOWN",
        ),
        stat("Runners online", f"sum({ONLINE}) or vector(0)", thresholds((None, RED), (1, "text"))),
        stat("Runners busy", f"sum({BUSY}) or vector(0)", calm),
        stat("Runners offline", count.format(f"{ONLINE} == 0"), warn),
        stat("Jobs running", count.format(RUNNING), calm),
        stat("Jobs waiting", count.format(PENDING), calm),
        stat(
            "Longest wait",
            f"max(time() - {PENDING}) or vector(0)",
            thresholds((None, "text"), (900, "#e76624"), (3600, RED)),
            unit="s",
        ),
        stat(
            "Stuck jobs",
            count.format(f'github_job_pending_since_seconds{{{JOBS},reason=~"no_runner|runners_offline"}}'),
            warn,
            description="Waiting jobs whose labels match no online runner: they will not start by themselves.",
        ),
    ]


def pending_table() -> dict:
    columns = {
        "Value": "Waiting",
        "reason": "Why",
        "repo": "Repository",
        "workflow": "Workflow",
        "job_name": "Job",
        "branch": "Branch",
        "event": "Event",
        "actor": "By",
        "labels": "Needs labels",
        "owner": "Owner",
        "url": "Link",
    }
    reason_text = mappings(REASONS)
    whole_run = [{"type": "special", "options": {"match": "empty", "result": {"text": "(whole run)", "index": 0}}}]
    return table(
        "Pending jobs",
        [target(f"time() - {PENDING}", instant=True, table=True)],
        [organize(columns, ("Time", "instance", "job", "state", "__name__"))],
        [
            override("Waiting", ("unit", "s"), ("custom.width", 110)),
            override(
                "Why", ("mappings", reason_text), ("custom.cellOptions", {"type": "color-text"}), ("custom.width", 180)
            ),
            override("Job", ("mappings", whole_run)),
            override("Event", ("custom.width", 110)),
            override("By", ("custom.width", 90)),
            override("Owner", ("custom.width", 130)),
            link_column(),
        ],
        sort="Waiting",
        description="Every job that has not started, longest waiting first.",
    )


def runners_table() -> dict:
    by = "owner, runner"
    current = f'label_replace({RUNNING}, "in_repo", "$1", "repo", "(.*)")'
    targets = [
        target(
            f"({STATE}) * on (owner, repo, runner) group_left (scope, group, labels, os, version) "
            f"github_runner_info{{{RUNNERS}}}",
            instant=True,
            table=True,
            ref="A",
        ),
        target(
            f"max by ({by}, in_repo, workflow, job_name, url) (time() - {current})", instant=True, table=True, ref="B"
        ),
        target(f"max by ({by}) (avg_over_time({BUSY}[$__range]))", instant=True, table=True, ref="C"),
    ]
    columns = {
        "runner": "Runner",
        "Value #A": "State",
        "in_repo": "Running for",
        "workflow": "Workflow",
        "job_name": "Job",
        "Value #B": "Since",
        "Value #C": "Busy (time range)",
        "labels": "Labels",
        "repo": "Only for",
        "group": "Group",
        "os": "OS",
        "version": "Version",
        "owner": "Owner",
        "url": "Link",
    }
    return table(
        "Runners",
        targets,
        [{"id": "merge", "options": {}}, organize(columns, ("Time", "instance", "job", "scope", "__name__"))],
        [
            override(
                "State",
                ("mappings", mappings(STATES)),
                ("custom.cellOptions", {"type": "color-text"}),
                ("custom.width", 90),
            ),
            override("Since", ("unit", "s"), ("custom.width", 90)),
            override("OS", ("custom.width", 70)),
            override("Version", ("custom.width", 80)),
            override("Group", ("custom.width", 90)),
            override(
                "Busy (time range)",
                ("unit", "percentunit"),
                ("min", 0),
                ("max", 1),
                ("custom.cellOptions", {"type": "gauge", "mode": "basic"}),
                fixed(BLUE),
            ),
            link_column(),
        ],
        sort="State",
        description="Every registered runner and, when it is busy, what it is running.",
    )


def state_timeline() -> dict:
    return panel(
        "state-timeline",
        "Runner state over time",
        [target(STATE, "{{runner}}")],
        # No thresholds: with them the legend shows number ranges instead of the states.
        defaults={"mappings": mappings(STATES), "custom": {"fillOpacity": 85, "lineWidth": 0}},
        options={
            "mergeValues": True,
            "showValue": "never",
            "rowHeight": 0.8,
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "single"},
        },
    )


def load_panels() -> list[dict]:
    reasons = timeseries(
        "Waiting jobs by reason",
        [
            target(f"count by (reason) ({PENDING})", "{{reason}}", ref="A"),
            target(f"count({PENDING})", "Total", ref="B"),
        ],
        "none",
        "The coloured bands are stacked: the top edge of a band is its own count plus the bands under it, and the "
        "dashed line is the total. Hover for the exact number of each reason, or click a name in the legend to see "
        "one reason alone.",
        stack=True,
    )
    reasons["fieldConfig"]["overrides"] = [
        override(key, ("displayName", text), fixed(color)) for key, (text, color) in REASONS.items()
    ] + [
        override(
            "Total",
            ("custom.stacking", {"group": "A", "mode": "none"}),
            ("custom.fillOpacity", 0),
            ("custom.lineWidth", 1),
            ("custom.lineStyle", {"fill": "dash", "dash": [10, 10]}),
            fixed("text"),
        )
    ]
    capacity = timeseries(
        "Runners online and busy",
        [target(f"sum({ONLINE})", "Online", ref="A"), target(f"sum({BUSY})", "Busy", ref="B")],
        "none",
        "When busy touches online, new jobs have to wait.",
    )
    capacity["fieldConfig"]["overrides"] = [override("Online", fixed(GRAY)), override("Busy", fixed(BLUE))]
    return [reasons, capacity]


def quantile(q: float, by: str) -> str:
    return f"histogram_quantile({q}, sum by ({by}) (rate(github_job_queue_seconds_bucket{{{RAN}}}[1h])))"


def by_position(item: dict) -> dict:
    """Runner names are not known here, and colours picked from the name can give two runners the same one."""
    item["fieldConfig"]["defaults"]["color"] = {"mode": "palette-classic"}
    return item


def history_panels() -> list[dict]:
    finished = timeseries(
        "Jobs finished per hour, by result",
        [
            target(
                f"sum by (conclusion) (increase(github_jobs_completed_total{{{RAN}}}[$__interval]))", "{{conclusion}}"
            )
        ],
        "none",
        stack=True,
        bars=True,
        interval="1h",
    )
    finished["fieldConfig"]["overrides"] = [override(name, fixed(color)) for name, color in CONCLUSIONS.items()]
    run = "github_job_run_seconds"
    waits = timeseries(
        "Queue wait: typical and slow",
        [
            target(quantile(0.5, "le"), "half of the jobs waited less than", ref="A"),
            target(quantile(0.95, "le"), "95% waited less than", ref="B"),
        ],
        "s",
        "Time from a job's creation until a runner took it, for the jobs finished in the last hour.",
    )
    waits["fieldConfig"]["overrides"] = [
        override("half of the jobs waited less than", fixed(BLUE)),
        override("95% waited less than", fixed("#e76624")),
    ]
    by_runner = timeseries(
        "Slow queue wait (95th percentile) by runner",
        [target(quantile(0.95, "le, runner"), "{{runner}}")],
        "s",
    )
    return [
        waits,
        by_position(by_runner),
        finished,
        bars(
            "Slowest workflows (average job run time)",
            f"topk(10, sum by (repo, workflow) (increase({run}_sum{{{RAN}}}[$__range])) "
            f"/ sum by (repo, workflow) (increase({run}_count{{{RAN}}}[$__range]) > 0))",
            "{{repo}} · {{workflow}}",
            "s",
        ),
        bars(
            "Runner time by repository",
            f"topk(10, sum by (repo) (increase({run}_sum{{{RAN}}}[$__range])) > 0)",
            "{{repo}}",
            "s",
            "Total time jobs of each repository ran in the time range.",
        ),
        bars(
            "Failed runs by repository",
            f'topk(10, sum by (repo) (increase(github_workflow_runs_total{{{JOBS},conclusion="failure"}}[$__range])) '
            f'/ sum by (repo) (increase(github_workflow_runs_total{{{JOBS},conclusion=~"success|failure"}}[$__range])'
            " > 0) > 0)",
            "{{repo}}",
            "percentunit",
            "Share of the successful and failed runs that failed.",
            color=RED,
        ),
    ]


def health_panels() -> list[dict]:
    calm, warn = thresholds((None, "text")), thresholds((None, "text"), (1, RED))
    requests = timeseries(
        "GitHub API requests per minute",
        [target(f"sum by (result) (rate(github_api_requests_total{{{OWNER}}}[5m])) * 60", "{{result}}")],
        "none",
        "not_modified answers are free: nothing had changed.",
        stack=True,
    )
    requests["fieldConfig"]["overrides"] = [
        override(name, fixed(color)) for name, color in (("fresh", BLUE), ("not_modified", GRAY), ("error", RED))
    ]
    return [
        stat(
            "Since the last good poll",
            f"max(time() - github_exporter_last_success_timestamp_seconds{{{OWNER}}})",
            thresholds((None, "text"), (600, RED)),
            unit="s",
        ),
        stat("Repositories watched", f"sum(github_exporter_repos{{{OWNER}}})", calm),
        stat("Repositories failing", f"sum(github_exporter_failed_repos{{{OWNER}}})", warn),
        stat(
            "Missing permissions",
            f"count(github_exporter_missing_permission{{{OWNER}}}) or vector(0)",
            warn,
            description="GitHub refused something the exporter asked for; see the exporter's log.",
        ),
        timeseries(
            "GitHub API requests left this hour",
            [
                target(f"github_api_rate_limit_remaining{{{OWNER}}}", "left"),
                target(f"github_api_rate_limit{{{OWNER}}}", "allowed per hour"),
            ],
            "none",
            "GitHub sets this limit, not Axirunners. A GitHub App installation gets 5,000 requests per "
            "hour, plus 50 for each repository above 20, up to 12,500 (15,000 on GitHub Enterprise "
            "Cloud); GitHub does not sell more. The whole allowance refills in one step, so the line "
            "saws. Answers of 'not modified' are free. If it runs out, GitHub refuses requests until the "
            "refill and the exporter waits. To use less, keep a share back, or set a ceiling of your "
            "own, see POLL_INTERVAL, SLOW_INTERVAL, SWEEP_INTERVAL, RESERVE_PERCENT and "
            "MAX_REQUESTS_PER_HOUR in the README.",
        ),
        stat(
            "Allowance refills in",
            f"clamp_min(max(github_api_rate_limit_reset_timestamp_seconds{{{OWNER}}}) - time(), 0)",
            calm,
            unit="s",
            description="GitHub counts API requests in one-hour windows and refills the whole allowance at once, "
            "whatever you used.",
        ),
        requests,
    ]


def variable(name: str, label: str, query: str) -> dict:
    return {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": DATASOURCE,
        "query": {"query": query, "refId": name},
        "definition": query,
        "includeAll": True,
        "multi": True,
        "allValue": ".*",
        "refresh": 2,
        "sort": 1,
        "current": {"text": "All", "value": "$__all"},
    }


def layout(sections: list[tuple[str, list[tuple[dict, int, int]]]]) -> list[dict]:
    """Rows of ``(panel, width, height)``, placed left to right and wrapped at 24."""
    panels: list[dict] = []
    y = 0
    for title, items in sections:
        panels.append(
            {
                "type": "row",
                "title": title,
                "collapsed": False,
                "panels": [],
                "gridPos": {"x": 0, "y": y, "w": 24, "h": 1},
            }
        )
        y, x, tallest = y + 1, 0, 0
        for item, width, height in items:
            if x + width > 24:
                x, y, tallest = 0, y + tallest, 0
            item["gridPos"] = {"x": x, "y": y, "w": width, "h": height}
            panels.append(item)
            x, tallest = x + width, max(tallest, height)
        y += tallest
    for number, item in enumerate(panels, start=1):
        item["id"] = number
    return panels


def build() -> dict:
    health = health_panels()
    sections = [
        ("Now", [(tile, 3, 4) for tile in now_tiles()]),
        ("Waiting", [(pending_table(), 24, 11)]),
        ("Runners", [(runners_table(), 24, 8), (state_timeline(), 24, 4)]),
        ("Load", [(item, 12, 8) for item in load_panels()]),
        ("History (since the exporter started)", [(item, 12, 9) for item in history_panels()]),
        (
            "Exporter",
            [(item, 6, 4) for item in health[:4]] + [(health[4], 8, 7), (health[5], 4, 7), (health[6], 12, 7)],
        ),
    ]
    return {
        "uid": "axirunners",
        "title": "Axirunners | GitHub Actions Runners",
        "description": "Self-hosted runners, pending jobs and their history, from axirunners-exporter.",
        "tags": ["github", "ci"],
        "schemaVersion": 41,
        "editable": True,
        "graphTooltip": 1,
        "refresh": "30s",
        "time": {"from": "now-24h", "to": "now"},
        "links": [],
        "annotations": {"list": []},
        "templating": {
            "list": [
                {
                    "name": "datasource",
                    "label": "Data source",
                    "type": "datasource",
                    "query": "prometheus",
                    "current": {},
                },
                variable("owner", "Owner", "label_values(github_exporter_up, owner)"),
                variable(
                    "repo",
                    "Repository",
                    'label_values({__name__=~"github_job_pending_since_seconds|github_job_running_since_seconds|'
                    'github_workflow_runs_total",owner=~"$owner"}, repo)',
                ),
                variable("runner", "Runner", 'label_values(github_runner_info{owner=~"$owner"}, runner)'),
            ]
        },
        "panels": layout(sections),
    }


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    args.out.write_text(render(), encoding="utf-8")
    print(args.out)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
