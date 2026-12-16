#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Demo data: an invented organization whose runners take invented jobs.

Usage:
    uv run python -m tools.demo backfill --out demo.om [--hours 24] [--ahead 2]
    uv run python -m tools.demo serve [--port 9555]

``backfill`` runs the real exporter code against the fake GitHub API on a simulated clock and writes what Prometheus
would have scraped, for ``promtool tsdb create-blocks-from openmetrics``. ``serve`` answers the API over HTTP, so
that a running exporter can be pointed at it with GITHUB_API_URL.
"""

import argparse
import math
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from prometheus_client import CollectorRegistry

from github_runners_exporter.accounts import token_accounts
from github_runners_exporter.collector import Collector
from github_runners_exporter.metrics import History, SnapshotCollector
from tools.fake_github import API, FakeGitHub, iso

ORG = "acme-robotics"
LINUX = ("self-hosted", "linux", "x64")
GPU = ("self-hosted", "linux", "x64", "gpu")
MAC = ("self-hosted", "macOS", "arm64")
ARM = ("self-hosted", "linux", "arm64")
HOSTED = ("ubuntu-latest",)

# repo -> workflow -> [(job, labels, mean seconds, chance of failing)]
WORKFLOWS = {
    "web-app": {
        "CI": [("lint", LINUX, 90, 0.03), ("unit tests", LINUX, 260, 0.08), ("build", LINUX, 420, 0.04)],
        "Deploy": [("deploy", LINUX, 180, 0.03)],
    },
    "api-gateway": {
        "CI": [("test", LINUX, 330, 0.06), ("docker image", LINUX, 280, 0.02)],
        "Security scan": [("semgrep", LINUX, 120, 0.01)],
    },
    "mobile-sdk": {"Build": [("android", LINUX, 620, 0.07), ("ios", MAC, 780, 0.09)]},
    "firmware": {"Firmware": [("cross build", ARM, 540, 0.05), ("unit tests", ARM, 200, 0.10)]},
    "ml-pipeline": {"Train": [("train", GPU, 800, 0.12)], "Evaluate": [("evaluate", GPU, 350, 0.05)]},
    "infra": {"Terraform": [("plan", LINUX, 75, 0.02), ("apply", LINUX, 140, 0.04)]},
    "handbook": {"Docs": [("publish", HOSTED, 60, 0.01)]},
}
# Runs started per hour at the daily average.
RUNS_PER_HOUR = 14
KEPT_RUNS = 60


class Simulation:
    def __init__(self, fake: FakeGitHub, stuck_at: float, seed: int = 7):
        self.fake = fake
        self.random = random.Random(seed)
        self.stuck_at = stuck_at
        self.stuck_added = False
        self.ends: dict[int, tuple[float, dict, str]] = {}  # job id -> (when, job, conclusion)
        self.open: list[tuple] = []  # (repo, run)
        self.hosted_number = 0

        org = fake.add_org(ORG)
        for name in WORKFLOWS:
            fake.add_repo(ORG, name, private=name != "handbook", pushed_at=fake.clock())
        org.runners += [
            fake.runner("builder-01", [*LINUX, "docker"]),
            fake.runner("builder-02", [*LINUX, "docker"]),
            fake.runner("builder-03", [*LINUX]),
            fake.runner("gpu-01", list(GPU)),
            fake.runner("mac-mini-01", list(MAC), os="macOS"),
        ]
        org.repos["firmware"].runners.append(fake.runner("edge-arm-01", list(ARM)))
        fake.add_group(ORG, "Default", org.runners, public=True)
        self.runners = org.runners + org.repos["firmware"].runners
        self.org = org

    # -- one step of time -----------------------------------------------------------------------------------------

    def step(self, now: float, seconds: float) -> None:
        self._finish(now)
        self._outages(now)
        hour = (now % 86400) / 3600
        rate = RUNS_PER_HOUR * (1 + 0.9 * math.sin((hour - 9) / 24 * 2 * math.pi)) / 3600
        for _ in range(int(seconds)):
            if self.random.random() < rate:
                self._new_run()
        if not self.stuck_added and now >= self.stuck_at:
            self._add_stuck()
        self._assign(now)

    def _new_run(self) -> None:
        repo = self.org.repos[self.random.choice(list(WORKFLOWS))]
        workflow = self.random.choice(list(WORKFLOWS[repo.name]))
        branch = self.random.choice(["main", "main", "feat/sensor-api", "fix/retry", "chore/deps"])
        run = self.fake.add_run(
            repo,
            workflow,
            head_branch=branch,
            event="push" if branch == "main" else "pull_request",
            triggering_actor={"login": self.random.choice(["dana", "lee", "sam", "noor", "kai"])},
        )
        for job, labels, _, _ in WORKFLOWS[repo.name][workflow]:
            self.fake.add_job(repo, run, job, labels)
        repo.pushed_at = self.fake.clock()
        self.open.append((repo, run))
        finished = [number for number, old in repo.runs.items() if old["status"] == "completed"]
        for number in finished[: max(len(repo.runs) - KEPT_RUNS, 0)]:
            del repo.runs[number], repo.jobs[number]

    def _add_stuck(self) -> None:
        """Three things that will not move by themselves, one for each way of being stuck."""
        self.stuck_added = True
        ml, web = self.org.repos["ml-pipeline"], self.org.repos["web-app"]
        run = self.fake.add_run(ml, "Benchmark", event="schedule", triggering_actor={"login": "noor"})
        self.fake.add_job(ml, run, "benchmark (windows)", ("self-hosted", "windows", "gpu"))
        run = self.fake.add_run(web, "Deploy", status="waiting", triggering_actor={"login": "sam"})
        self.fake.add_job(web, run, "deploy production", LINUX, status="waiting")
        self.fake.add_run(web, "Deploy", status="pending", triggering_actor={"login": "lee"})

    def _assign(self, now: float) -> None:
        for repo, run in self.open:
            for job in repo.jobs[run["id"]]:
                if job["status"] != "queued":
                    continue
                if tuple(job["labels"]) == HOSTED:
                    self.hosted_number += 1
                    self.fake.start_job(job, f"GitHub Actions {self.hosted_number}", "GitHub Actions")
                else:
                    runner = self._idle_runner(repo.name, job["labels"])
                    if runner is None:
                        continue
                    runner["busy"] = True
                    self.fake.start_job(job, runner["name"])
                _, _, mean, failing = next(
                    (spec for spec in WORKFLOWS[repo.name][run["name"]] if spec[0] == job["name"]), (0, 0, 120, 0)
                )
                conclusion = "failure" if self.random.random() < failing else "success"
                self.ends[job["id"]] = (now + mean * self.random.uniform(0.6, 1.6), job, conclusion)
                run.update(status="in_progress", updated_at=iso(now))

    def _idle_runner(self, repo: str, labels: list[str]) -> dict | None:
        for runner in self.runners:
            if runner["busy"] or runner["status"] != "online":
                continue
            if runner["name"] == "edge-arm-01" and repo != "firmware":
                continue
            if set(labels) <= {label["name"] for label in runner["labels"]}:
                return runner
        return None

    def _finish(self, now: float) -> None:
        for number, (when, job, conclusion) in list(self.ends.items()):
            if when <= now:
                self.fake.finish_job(job, conclusion)
                for runner in self.runners:
                    if runner["name"] == job["runner_name"]:
                        runner["busy"] = False
                del self.ends[number]
        for repo, run in list(self.open):
            jobs = repo.jobs[run["id"]]
            if jobs and all(job["status"] == "completed" for job in jobs):
                failed = any(job["conclusion"] == "failure" for job in jobs)
                self.fake.finish_run(run, "failure" if failed else "success")
                self.open.remove((repo, run))

    def _outages(self, now: float) -> None:
        """gpu-01 drops out for 25 minutes every 7 hours, builder-03 for 50 minutes every 11."""
        for name, every, lasting in (("gpu-01", 7 * 3600, 1500), ("builder-03", 11 * 3600, 3000)):
            runner = next(r for r in self.runners if r["name"] == name)
            down = now % every < lasting and not runner["busy"]
            runner["status"] = "offline" if down else "online"


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Inline:
    """An executor that runs in the calling thread: the simulation must be repeatable."""

    map = staticmethod(map)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def backfill(now: float, hours: float, ahead: float, step: int = 30, seed: int = 7) -> str:
    """OpenMetrics text of everything scraped from ``hours`` before ``now`` to ``ahead`` hours after it."""
    start = int(now - hours * 3600)
    clock = Clock(start)
    fake = FakeGitHub(clock)
    simulation = Simulation(fake, stuck_at=now - min(hours, 3) * 3600 * 0.8, seed=seed)
    registry = CollectorRegistry()
    accounts = token_accounts((ORG,), "demo", API, fake, clock)
    collector = Collector(accounts, History(registry, clock), clock, Inline())
    registry.register(SnapshotCollector(collector.snapshot))
    families: dict[str, list[str]] = {}
    for moment in range(start, int(now + ahead * 3600), step):
        clock.now = moment
        if moment % 3600 < step:  # GitHub's budget starts again every hour
            fake.remaining = fake.limit
        simulation.step(moment, step)
        collector.poll()
        for family in registry.collect():
            header = f"# HELP {family.name} {_escape(family.documentation)}\n# TYPE {family.name} {family.type}"
            lines = families.setdefault(family.name, [header])
            for sample in family.samples:
                labels = {"job": "github_runners", "instance": "localhost:9504", **sample.labels}
                text = ",".join(f'{key}="{_escape(value)}"' for key, value in labels.items())
                lines.append(f"{sample.name}{{{text}}} {sample.value} {moment}")
    return "\n".join(line for lines in families.values() for line in lines) + "\n# EOF\n"


def server(port: int, seed: int = 7) -> tuple[ThreadingHTTPServer, FakeGitHub, Simulation]:
    fake = FakeGitHub(time.time)
    simulation = Simulation(fake, stuck_at=time.time(), seed=seed)
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._answer("GET")

        def do_POST(self):
            self._answer("POST")

        def _answer(self, method: str) -> None:
            headers = {key: self.headers[key] for key in ("Authorization", "If-None-Match") if key in self.headers}
            with lock:
                status, extra, body = fake(method, self.path, headers)
            self.send_response(status)
            for key, value in extra.items():
                # The fake writes links to its own address; point them at this server.
                self.send_header(key, value.replace(API, f"http://127.0.0.1:{httpd.server_port}"))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return httpd, fake, simulation


def advance(simulation: Simulation, stop: threading.Event, seconds: float = 1) -> None:
    while not stop.wait(seconds):
        simulation.fake.remaining = simulation.fake.limit
        simulation.step(time.time(), seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    fill = commands.add_parser("backfill")
    fill.add_argument("--out", type=Path, required=True)
    fill.add_argument("--hours", type=float, default=24)
    fill.add_argument("--ahead", type=float, default=2)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=9555)
    args = parser.parse_args(argv)
    if args.command == "backfill":
        args.out.write_text(backfill(time.time(), args.hours, args.ahead), encoding="utf-8")
        print(args.out)
        return 0
    httpd, _, simulation = server(args.port)
    stop = threading.Event()
    threading.Thread(target=advance, args=(simulation, stop), daemon=True).start()
    print(f"fake GitHub API on http://127.0.0.1:{httpd.server_port} (GITHUB_ORGS={ORG}, any GITHUB_TOKEN)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        httpd.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
