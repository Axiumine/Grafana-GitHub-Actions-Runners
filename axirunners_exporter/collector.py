# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Polls GitHub and keeps the state the metrics are built from.

Repositories with something going on are polled on every cycle, the others every ``slow_interval``, so that the
requests stay inside the hourly limit even when GitHub counts the unchanged answers too.
"""

import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Executor
from dataclasses import dataclass, field, replace

from .accounts import Account
from .client import ApiError, RateLimitedError
from .metrics import History
from .model import (
    AccountHealth,
    Job,
    Repo,
    Run,
    Runner,
    RunnerGroup,
    Snapshot,
    parse_jobs,
    parse_repos,
    parse_run,
    parse_run_page,
    parse_runner,
    parse_runs,
    parse_workflows,
)
from .pending import run_entries, usable_runners

log = logging.getLogger(__name__)

SWEEP_STATUSES = ("queued", "in_progress", "waiting", "pending", "requested", "action_required")
# A repository is polled on every cycle when it was pushed to, or ran something, this recently.
RECENT_PUSH = 86400
RECENT_RUN = 3600
# A run that has waited longer than this is looked at less often.
OLD_RUN = 3600
OLD_RUN_REFRESH = 300
# Below this share of the hourly limit, only unfinished runs are followed.
LOW_BUDGET = 0.10
# Finished runs remembered so that none is counted twice.
RECORDED_LIMIT = 100_000
NEVER = float("-inf")
ORG_RUNNERS = "organization_self_hosted_runners"
REPO_RUNNERS = "administration"


@dataclass
class OpenRun:
    run: Run
    checked_at: float
    jobs: tuple[Job, ...] = ()
    jobs_at: float = NEVER


@dataclass
class RepoState:
    repo: Repo
    polled_at: float = NEVER
    swept_at: float = NEVER
    runners_at: float = NEVER
    newest_run: float = 0.0
    runners: tuple[Runner, ...] = ()
    runs: dict[int, OpenRun] = field(default_factory=dict)
    # workflow file -> workflow name
    workflows: dict[str, str] = field(default_factory=dict)
    workflows_at: float = NEVER


@dataclass
class AccountState:
    account: Account
    repos: dict[str, RepoState] = field(default_factory=dict)
    repos_at: float = NEVER
    groups_at: float = NEVER
    groups: tuple[RunnerGroup, ...] | None = None
    org_runners: tuple[Runner, ...] = ()
    blocked_until: float = 0.0
    up: bool = False
    succeeded_at: float = 0.0
    failed_repos: int = 0
    # permission GitHub refused -> when; asked again every slow interval
    refused: dict[str, float] = field(default_factory=dict)


def _refused(error: ApiError) -> bool:
    """A 403 that means the App or token lacks a permission, not that one repository is closed."""
    return error.status == 403 and "not accessible" in str(error)


class Collector:
    def __init__(
        self,
        accounts: Callable[[], Sequence[Account]],
        history: History,
        clock: Callable[[], float],
        executor: Executor,
        slow_interval: float = 600,
        sweep_interval: float = 3600,
        reserve: float = LOW_BUDGET,
    ):
        self._accounts = accounts
        self._history = history
        self._clock = clock
        self._executor = executor
        self._slow = slow_interval
        self._sweep = sweep_interval
        self._reserve = reserve
        self._states: dict[str, AccountState] = {}
        self._recorded: dict[tuple, None] = {}
        self._lock = threading.Lock()
        # Only what finishes from now on is history.
        self._started = clock()
        self._snapshot = Snapshot()

    def snapshot(self) -> Snapshot:
        return self._snapshot

    def poll(self) -> None:
        self._history.flush()
        try:
            accounts = self._accounts()
        except Exception as error:  # the metrics must still say that nothing is being read
            log.warning("cannot list the accounts: %s", error, exc_info=not isinstance(error, ApiError))
            for state in self._states.values():
                state.up = False
        else:
            states = {}
            for account in accounts:
                state = self._states.get(account.owner) or AccountState(account)
                state.account = account
                states[account.owner] = state
            self._states = states
            for state in states.values():
                self._poll_account(state)
        self._snapshot = self._build()

    def _poll_account(self, state: AccountState) -> None:
        now = self._clock()
        if now < state.blocked_until:
            return
        try:
            self._refresh_repos(state, now)
            if state.account.is_org:
                self._refresh_org_runners(state, now)
            due = [repo for repo in state.repos.values() if self._is_due(repo, now)]
            client = state.account.client
            if client.limit and client.remaining < client.limit * self._reserve:
                log.warning(
                    "%s: %d API requests left, following unfinished runs only", client.base_url, client.remaining
                )
                due = [repo for repo in due if repo.runs]
            results = list(self._executor.map(lambda repo: self._poll_repo(state, repo), due))
            # Raised only now that every worker has stopped: they change what the snapshot is built from.
            for result in results:
                if isinstance(result, RateLimitedError):
                    raise result
            state.failed_repos = results.count(False)
            # One failing repository on a quiet night is not a failing account.
            if len(due) > 1 and state.failed_repos == len(due):
                raise ApiError(0, "every repository poll failed")
        except RateLimitedError as error:
            log.warning("%s: rate limited until %d: %s", state.account.owner, error.retry_at, error)
            state.blocked_until = error.retry_at
            state.up = False
        except Exception as error:  # one account must not stop the others
            log.warning("%s: %s", state.account.owner, error, exc_info=not isinstance(error, ApiError))
            state.up = False
        else:
            state.up = True
            state.succeeded_at = now

    def _refresh_repos(self, state: AccountState, now: float) -> None:
        if now - state.repos_at < self._slow:
            return
        account = state.account
        if account.installation:
            path = "/installation/repositories?per_page=100"
            repos = account.client.get_all(path, lambda body: parse_repos(body["repositories"]))
        else:
            repos = account.client.get_all(f"/orgs/{account.owner}/repos?per_page=100&type=all", parse_repos)
        known = state.repos
        state.repos = {}
        for repo in repos:
            if not repo.archived:
                state.repos[repo.name] = entry = known.get(repo.name) or RepoState(repo)
                entry.repo = repo
        state.repos_at = now

    def _refresh_org_runners(self, state: AccountState, now: float) -> None:
        if now - state.refused.get(ORG_RUNNERS, NEVER) < self._slow:
            return
        owner, client = state.account.owner, state.account.client
        try:
            runners = client.get_all(
                f"/orgs/{owner}/actions/runners?per_page=100",
                lambda body: [parse_runner(owner, "", item) for item in body["runners"]],
            )
        except RateLimitedError:
            raise
        except ApiError as error:
            if error.status != 403:
                raise
            log.warning("%s: not allowed to read the runners: %s", owner, error)
            state.refused[ORG_RUNNERS] = now
            state.org_runners, state.groups = (), None
            return
        state.refused.pop(ORG_RUNNERS, None)
        known = {number for group in state.groups or () for number in group.runner_ids}
        # A runner registered since the groups were read would look closed to every repository.
        unknown = state.groups is not None and any(runner.id not in known for runner in runners)
        if unknown or now - state.groups_at >= self._slow:
            state.groups = self._fetch_groups(state)
            state.groups_at = now
        names = {number: group.name for group in state.groups or () for number in group.runner_ids}
        state.org_runners = tuple(replace(runner, group=names.get(runner.id, "")) for runner in runners)

    def _fetch_groups(self, state: AccountState) -> tuple[RunnerGroup, ...] | None:
        client = state.account.client
        base = f"/orgs/{state.account.owner}/actions/runner-groups"
        try:
            groups = []
            for item in client.get_all(f"{base}?per_page=100", lambda body: body["runner_groups"]):
                ids = client.get_all(
                    f"{base}/{item['id']}/runners?per_page=100", lambda body: [r["id"] for r in body["runners"]]
                )
                repos: list[str] = []
                if item["visibility"] == "selected":
                    repos = client.get_all(
                        f"{base}/{item['id']}/repositories?per_page=100",
                        lambda body: [r["name"] for r in body["repositories"]],
                    )
                groups.append(
                    RunnerGroup(
                        item["id"],
                        item["name"],
                        item["visibility"],
                        item.get("allows_public_repositories", False),
                        frozenset(repos),
                        frozenset(ids),
                    )
                )
        except RateLimitedError:
            raise
        except ApiError as error:
            log.warning("%s: cannot read the runner groups: %s", state.account.owner, error)
            # Not allowed: there are no groups to know. Anything else passes: keep what was read before.
            return None if error.status in (403, 404) else state.groups
        return tuple(groups)

    def _is_due(self, repo: RepoState, now: float) -> bool:
        busy = repo.runs or repo.runners
        recent = now - repo.repo.pushed_at < RECENT_PUSH or now - repo.newest_run < RECENT_RUN
        return bool(busy) or recent or now - repo.polled_at >= self._slow

    def _poll_repo(self, state: AccountState, repo: RepoState) -> bool | RateLimitedError:
        now = self._clock()
        try:
            self._refresh_repo_runners(state, repo, now)
            listed = self._refresh_runs(state, repo, now)
            read = self._refresh_jobs(state, repo, now)
        except RateLimitedError as error:
            return error
        except Exception as error:  # one odd repository must not stop the others
            log.warning(
                "%s/%s: %s", state.account.owner, repo.repo.name, error, exc_info=not isinstance(error, ApiError)
            )
            return False
        if listed and read:
            repo.polled_at = now
        return listed and read

    def _refresh_repo_runners(self, state: AccountState, repo: RepoState, now: float) -> None:
        if now - state.refused.get(REPO_RUNNERS, NEVER) < self._slow:
            return
        if not repo.runners and now - repo.runners_at < self._slow:
            return
        owner, name = state.account.owner, repo.repo.name
        try:
            runners = state.account.client.get_all(
                f"/repos/{owner}/{name}/actions/runners?per_page=100",
                lambda body: [parse_runner(owner, name, item) for item in body["runners"]],
            )
        except RateLimitedError:
            raise
        except ApiError as error:
            if error.status not in (403, 404):
                raise
            repo.runners = ()
            if _refused(error):
                log.warning("%s: not allowed to read repository runners: %s", owner, error)
                state.refused[REPO_RUNNERS] = now
                for other in list(state.repos.values()):
                    other.runners = ()
        else:
            state.refused.pop(REPO_RUNNERS, None)
            repo.runners = tuple(runners)
        repo.runners_at = now

    def _refresh_runs(self, state: AccountState, repo: RepoState, now: float) -> bool:
        """False when an old run could not be looked up."""
        client = state.account.client
        base = f"/repos/{state.account.owner}/{repo.repo.name}/actions/runs"
        total, runs = client.get(f"{base}?per_page=50&exclude_pull_requests=true", parse_run_page)
        listed = {run.id for run in runs}
        for run in runs:
            self._observe(state, repo, run, now)
        if total <= len(runs):
            repo.swept_at = now
        elif now - repo.swept_at >= self._sweep:
            # A run can stay unfinished for days, long after it has left the first page.
            for status in SWEEP_STATUSES:
                path = f"{base}?status={status}&per_page=100&exclude_pull_requests=true"
                for run in client.get_all(path, parse_runs, max_pages=3):
                    if run.id not in listed:
                        self._observe(state, repo, run, now)
            repo.swept_at = now
        complete = True
        for number, tracked in list(repo.runs.items()):
            if number in listed or now - tracked.checked_at < self._refresh_after(tracked.run, now):
                continue
            try:
                run = client.get(f"{base}/{number}", parse_run)
            except RateLimitedError:
                raise
            except ApiError as error:
                if error.status == 404:
                    del repo.runs[number]
                else:
                    log.warning("%s/%s run %d: %s", state.account.owner, repo.repo.name, number, error)
                    complete = False
                continue
            tracked.checked_at = now
            self._observe(state, repo, run, now)
        return complete

    def _refresh_jobs(self, state: AccountState, repo: RepoState, now: float) -> bool:
        """False when the jobs of some run could not be read."""
        complete = True
        for tracked in repo.runs.values():
            if now - tracked.jobs_at < self._refresh_after(tracked.run, now):
                continue
            try:
                tracked.jobs = tuple(self._jobs(state, repo, tracked.run))
            except RateLimitedError:
                raise
            except ApiError as error:
                log.warning("%s/%s run %d: %s", state.account.owner, repo.repo.name, tracked.run.id, error)
                complete = False
                continue
            tracked.jobs_at = now
        return complete

    def _named(self, state: AccountState, repo: RepoState, run: Run, now: float) -> Run:
        """A run's own name can be a title made for that run (``run-name``); the workflow's name is stable."""
        if not run.path:
            return run
        if run.path not in repo.workflows and now - repo.workflows_at >= self._slow:
            path = f"/repos/{state.account.owner}/{repo.repo.name}/actions/workflows?per_page=100"
            repo.workflows_at = now
            try:
                repo.workflows = dict(state.account.client.get_all(path, parse_workflows))
            except RateLimitedError:
                repo.workflows_at = NEVER
                raise
            except ApiError as error:
                log.warning("%s/%s: cannot read the workflows: %s", state.account.owner, repo.repo.name, error)
        name = repo.workflows.get(run.path)
        return replace(run, workflow=name) if name else run

    def _observe(self, state: AccountState, repo: RepoState, run: Run, now: float) -> None:
        repo.newest_run = max(repo.newest_run, run.created_at)
        run = self._named(state, repo, run, now)
        if not run.is_open:
            repo.runs.pop(run.id, None)
            self._finish(state, repo, run)
            return
        tracked = repo.runs.get(run.id)
        if tracked is None:
            repo.runs[run.id] = OpenRun(run, checked_at=now)
        elif tracked.run != run:
            tracked.run = run
            tracked.jobs_at = NEVER

    def _refresh_after(self, run: Run, now: float) -> float:
        return 0 if run.status == "in_progress" or now - run.created_at < OLD_RUN else OLD_RUN_REFRESH

    def _jobs(self, state: AccountState, repo: RepoState, run: Run) -> list[Job]:
        path = f"/repos/{state.account.owner}/{repo.repo.name}/actions/runs/{run.id}/jobs?per_page=100&filter=latest"
        return state.account.client.get_all(path, parse_jobs)

    def _finish(self, state: AccountState, repo: RepoState, run: Run) -> None:
        owner, name = state.account.owner, repo.repo.name
        key = (run.id, run.attempt)  # not the repository's name: it can change
        if key in self._recorded or run.updated_at < self._started:
            return
        try:
            jobs = self._jobs(state, repo, run)
        except RateLimitedError:
            raise
        except ApiError as error:
            # Not remembered: it is counted when a later poll can read it.
            log.warning("%s/%s run %d: %s", owner, name, run.id, error)
            return
        registered = {runner.name for runner in (*state.org_runners, *repo.runners)}
        self._history.run(owner, name, run.workflow, run.conclusion)
        for job in jobs:
            # A re-run lists the jobs it did not repeat: they finished before this attempt began.
            if job.conclusion in ("", "skipped") or job.completed_at is None or job.completed_at < run.started_at:
                continue
            queued = ran = None
            if job.runner_name and job.started_at is not None:
                queued = job.started_at - job.created_at
                ran = job.completed_at - job.started_at
            runner = job.runner or "none"
            # An ephemeral runner has a new name for every job: a series each would never stop growing.
            if job.runner and runner != "github-hosted" and runner not in registered:
                runner = job.runner_group or "unregistered"
            self._history.job(owner, name, run.workflow, runner, job.conclusion, queued, ran)
        with self._lock:
            self._recorded[key] = None
            while len(self._recorded) > RECORDED_LIMIT:
                del self._recorded[next(iter(self._recorded))]

    def _build(self) -> Snapshot:
        runners: list[Runner] = []
        pending: dict[str, object] = {}
        running: dict[str, object] = {}
        health = []
        for state in self._states.values():
            owner, client = state.account.owner, state.account.client
            runners.extend(state.org_runners)
            for repo in state.repos.values():
                runners.extend(repo.runners)
                if not repo.runs:
                    continue
                usable = usable_runners(repo.repo, state.org_runners, state.groups, repo.runners)
                for tracked in repo.runs.values():
                    waits, runs = run_entries(owner, repo.repo.name, tracked.run, tracked.jobs, usable)
                    # Two series with the same labels would fail the whole scrape.
                    pending.update((job.url, job) for job in waits)
                    running.update((job.url, job) for job in runs)
            health.append(
                AccountHealth(
                    owner=owner,
                    up=state.up,
                    succeeded_at=state.succeeded_at,
                    repos=len(state.repos),
                    failed_repos=state.failed_repos,
                    missing_permissions=tuple(sorted(state.refused)),
                    rate_limit=client.limit,
                    rate_remaining=client.remaining,
                    requests=tuple(client.counts.items()),
                    rate_reset=client.reset_at,
                )
            )
        return Snapshot(tuple(runners), tuple(pending.values()), tuple(running.values()), tuple(health))
