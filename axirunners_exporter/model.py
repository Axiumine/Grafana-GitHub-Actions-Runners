# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""The GitHub objects the exporter works with, and what it publishes about them."""

from dataclasses import dataclass
from datetime import datetime

#: Run and job states that have not finished and are not running yet.
WAITING_STATUSES = ("queued", "waiting", "pending", "requested")


def parse_time(value: str | None) -> float | None:
    return datetime.fromisoformat(value).timestamp() if value else None


@dataclass(frozen=True)
class Repo:
    name: str
    private: bool
    pushed_at: float
    archived: bool


@dataclass(frozen=True)
class Runner:
    owner: str
    repo: str  # empty for an organization runner
    id: int
    name: str
    os: str
    online: bool
    busy: bool
    labels: tuple[str, ...]
    version: str = ""
    group: str = ""


@dataclass(frozen=True)
class RunnerGroup:
    id: int
    name: str
    visibility: str  # all, private or selected
    allows_public: bool
    repos: frozenset[str]
    runner_ids: frozenset[int]


@dataclass(frozen=True)
class Run:
    id: int
    attempt: int
    workflow: str
    branch: str
    event: str
    actor: str
    status: str
    conclusion: str
    created_at: float
    started_at: float
    updated_at: float
    url: str
    path: str = ""  # the workflow file; empty for the runs GitHub makes itself

    @property
    def is_open(self) -> bool:
        # A fork's run waiting for approval is "completed" to GitHub, but nothing has run.
        return self.status != "completed" or self.conclusion == "action_required"


@dataclass(frozen=True)
class Job:
    name: str
    status: str
    conclusion: str
    created_at: float
    started_at: float | None
    completed_at: float | None
    labels: tuple[str, ...]
    runner_name: str
    runner_group: str
    url: str

    @property
    def runner(self) -> str:
        """GitHub names each of its own machines differently; they count as one runner."""
        return "github-hosted" if self.runner_group == "GitHub Actions" else self.runner_name


def parse_repos(items: list) -> list[Repo]:
    return [
        Repo(item["name"], item["private"], parse_time(item.get("pushed_at")) or 0.0, item.get("archived", False))
        for item in items
    ]


def parse_runner(owner: str, repo: str, item: dict) -> Runner:
    return Runner(
        owner=owner,
        repo=repo,
        id=item["id"],
        name=item["name"],
        os=item.get("os") or "",
        online=item.get("status") == "online",
        busy=bool(item.get("busy")),
        labels=tuple(label["name"] for label in item.get("labels", ())),
        version=item.get("version") or "",
    )


def parse_run(item: dict) -> Run:
    path = (item.get("path") or "").split("@")[0]
    if path.startswith("dynamic/"):  # Dependabot, code scanning: named by their path
        workflow, path = path.removeprefix("dynamic/"), ""
    elif path:  # the file's name, until the workflow's own name is known
        workflow = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    else:
        workflow = item.get("name") or ""
    actor = item.get("triggering_actor") or item.get("actor") or {}
    created = parse_time(item["created_at"])
    return Run(
        id=item["id"],
        attempt=item.get("run_attempt") or 1,
        workflow=workflow,
        branch=item.get("head_branch") or "",
        event=item.get("event") or "",
        actor=actor.get("login") or "",
        status=item.get("status") or "",
        conclusion=item.get("conclusion") or "",
        created_at=created,
        started_at=parse_time(item.get("run_started_at")) or created,
        updated_at=parse_time(item.get("updated_at")) or created,
        url=item.get("html_url") or "",
        path=path,
    )


def parse_runs(body: dict) -> list[Run]:
    return [parse_run(item) for item in body["workflow_runs"]]


def parse_run_page(body: dict) -> tuple[int, list[Run]]:
    return body["total_count"], parse_runs(body)


def parse_workflows(body: dict) -> list[tuple[str, str]]:
    return [(item["path"], item["name"]) for item in body["workflows"]]


def parse_job(item: dict) -> Job:
    return Job(
        name=item["name"],
        status=item.get("status") or "",
        conclusion=item.get("conclusion") or "",
        created_at=parse_time(item.get("created_at")) or parse_time(item.get("started_at")) or 0.0,
        started_at=parse_time(item.get("started_at")),
        completed_at=parse_time(item.get("completed_at")),
        labels=tuple(item.get("labels") or ()),
        runner_name=item.get("runner_name") or "",
        runner_group=item.get("runner_group_name") or "",
        url=item.get("html_url") or "",
    )


def parse_jobs(body: dict) -> list[Job]:
    return [parse_job(item) for item in body["jobs"]]


@dataclass(frozen=True)
class PendingJob:
    owner: str
    repo: str
    workflow: str
    job: str
    branch: str
    event: str
    actor: str
    labels: tuple[str, ...]
    state: str
    reason: str
    url: str
    since: float


@dataclass(frozen=True)
class RunningJob:
    owner: str
    repo: str
    workflow: str
    job: str
    branch: str
    event: str
    actor: str
    labels: tuple[str, ...]
    runner: str
    url: str
    since: float


@dataclass(frozen=True)
class AccountHealth:
    owner: str
    up: bool
    succeeded_at: float
    repos: int
    failed_repos: int
    missing_permissions: tuple[str, ...]
    rate_limit: int | None
    rate_remaining: int | None
    requests: tuple[tuple[str, int], ...]
    rate_reset: float | None = None


@dataclass(frozen=True)
class Snapshot:
    runners: tuple[Runner, ...] = ()
    pending: tuple[PendingJob, ...] = ()
    running: tuple[RunningJob, ...] = ()
    accounts: tuple[AccountHealth, ...] = ()
