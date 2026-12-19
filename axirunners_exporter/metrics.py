# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""The Prometheus metrics: gauges from the latest snapshot, and history that accumulates."""

import threading
import time
from collections.abc import Callable

from prometheus_client import CollectorRegistry, Counter, Histogram, disable_created_metrics
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

from .model import Snapshot

disable_created_metrics()

QUEUE_BUCKETS = (5, 10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600)
RUN_BUCKETS = (10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600)

# "job" is Prometheus's own label for the scrape job, hence "job_name".
JOB_LABELS = ["owner", "repo", "workflow", "job_name", "branch", "event", "actor", "labels"]


class History:
    """Finished runs and jobs.

    A series that appears already at 1 loses that first event in ``increase()``. So a new series is created at 0
    and its first observation waits for a ``flush()`` at least ``min_age`` later, after Prometheus has seen the 0.
    """

    def __init__(self, registry: CollectorRegistry, clock: Callable[[], float] = time.monotonic, min_age: float = 20):
        self._clock = clock
        self._min_age = min_age
        self._runs = Counter(
            "github_workflow_runs",
            "Workflow runs finished since the exporter started.",
            ["owner", "repo", "workflow", "conclusion"],
            registry=registry,
        )
        self._jobs = Counter(
            "github_jobs_completed",
            "Jobs finished since the exporter started.",
            ["owner", "repo", "workflow", "runner", "conclusion"],
            registry=registry,
        )
        self._queue = Histogram(
            "github_job_queue_seconds",
            "How long a finished job waited for its runner.",
            ["owner", "repo", "workflow", "runner"],
            buckets=QUEUE_BUCKETS,
            registry=registry,
        )
        self._duration = Histogram(
            "github_job_run_seconds",
            "How long a finished job ran.",
            ["owner", "repo", "workflow", "runner"],
            buckets=RUN_BUCKETS,
            registry=registry,
        )
        self._seen: set[tuple] = set()
        self._deferred: list[tuple[float, Callable[[], None]]] = []
        self._lock = threading.Lock()

    def run(self, owner: str, repo: str, workflow: str, conclusion: str) -> None:
        with self._lock:
            self._apply(self._runs, (owner, repo, workflow, conclusion), lambda child: child.inc())

    def job(
        self,
        owner: str,
        repo: str,
        workflow: str,
        runner: str,
        conclusion: str,
        queued: float | None,
        ran: float | None,
    ) -> None:
        with self._lock:
            self._apply(self._jobs, (owner, repo, workflow, runner, conclusion), lambda child: child.inc())
            for histogram, seconds in ((self._queue, queued), (self._duration, ran)):
                if seconds is not None:
                    value = max(seconds, 0.0)
                    self._apply(histogram, (owner, repo, workflow, runner), lambda child, v=value: child.observe(v))

    def flush(self) -> None:
        with self._lock:
            now = self._clock()
            waiting, self._deferred = self._deferred, []
            for since, observe in waiting:
                if now - since >= self._min_age:
                    observe()
                else:
                    self._deferred.append((since, observe))

    def _apply(self, metric, labels: tuple, observe: Callable) -> None:
        child = metric.labels(*labels)
        key = (id(metric), labels)
        if key in self._seen:
            observe(child)
        else:
            self._deferred.append((self._clock(), lambda: (self._seen.add(key), observe(child))))


class SnapshotCollector:
    def __init__(self, snapshot: Callable[[], Snapshot]):
        self._snapshot = snapshot

    def collect(self):
        snapshot = self._snapshot()
        yield from _runners(snapshot)
        yield from _jobs(snapshot)
        yield from _health(snapshot)


def _runners(snapshot: Snapshot):
    info = GaugeMetricFamily(
        "github_runner_info",
        "A registered self-hosted runner.",
        labels=["owner", "repo", "runner", "scope", "group", "os", "labels", "version"],
    )
    online = GaugeMetricFamily(
        "github_runner_online", "1 when the runner is online.", labels=["owner", "repo", "runner"]
    )
    busy = GaugeMetricFamily(
        "github_runner_busy", "1 when the runner is running a job.", labels=["owner", "repo", "runner"]
    )
    for runner in snapshot.runners:
        key = [runner.owner, runner.repo, runner.name]
        scope = "repository" if runner.repo else "organization"
        labels = ",".join(sorted(runner.labels))
        info.add_metric([*key, scope, runner.group, runner.os, labels, runner.version], 1)
        online.add_metric(key, int(runner.online))
        busy.add_metric(key, int(runner.busy))
    yield info
    yield online
    yield busy


def _jobs(snapshot: Snapshot):
    pending = GaugeMetricFamily(
        "github_job_pending_since_seconds",
        "A job (or a run without jobs) that waits; the value is when it started waiting.",
        labels=[*JOB_LABELS, "state", "reason", "url"],
    )
    running = GaugeMetricFamily(
        "github_job_running_since_seconds",
        "A job that runs; the value is when it started.",
        labels=[*JOB_LABELS, "runner", "url"],
    )
    for job in snapshot.pending:
        pending.add_metric([*_job_values(job), job.state, job.reason, job.url], job.since)
    for job in snapshot.running:
        running.add_metric([*_job_values(job), job.runner, job.url], job.since)
    yield pending
    yield running


def _job_values(job) -> list[str]:
    return [job.owner, job.repo, job.workflow, job.job, job.branch, job.event, job.actor, ",".join(sorted(job.labels))]


def _health(snapshot: Snapshot):
    def gauge(name: str, text: str, *extra: str) -> GaugeMetricFamily:
        return GaugeMetricFamily(name, text, labels=["owner", *extra])

    up = gauge("github_exporter_up", "1 when the last poll of this account succeeded.")
    success = gauge("github_exporter_last_success_timestamp_seconds", "When a poll last succeeded.")
    repos = gauge("github_exporter_repos", "Repositories watched.")
    failed = gauge("github_exporter_failed_repos", "Repositories whose last poll failed.")
    missing = gauge("github_exporter_missing_permission", "A permission GitHub refused.", "permission")
    limit = gauge("github_api_rate_limit", "API requests allowed per hour.")
    remaining = gauge("github_api_rate_limit_remaining", "API requests left in this hour.")
    reset = gauge("github_api_rate_limit_reset_timestamp_seconds", "When the hourly API allowance refills.")
    requests = CounterMetricFamily("github_api_requests", "API requests made.", labels=["owner", "result"])
    for account in snapshot.accounts:
        owner = [account.owner]
        up.add_metric(owner, int(account.up))
        success.add_metric(owner, account.succeeded_at)
        repos.add_metric(owner, account.repos)
        failed.add_metric(owner, account.failed_repos)
        for permission in account.missing_permissions:
            missing.add_metric([account.owner, permission], 1)
        if account.rate_limit is not None:
            limit.add_metric(owner, account.rate_limit)
            remaining.add_metric(owner, account.rate_remaining)
        if account.rate_reset is not None:
            reset.add_metric(owner, account.rate_reset)
        for result, count in account.requests:
            requests.add_metric([account.owner, result], count)
    yield from (up, success, repos, failed, missing, limit, remaining, reset, requests)
