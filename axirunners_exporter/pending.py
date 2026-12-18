# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Which jobs of an unfinished run are waiting or running, and why each one waits."""

from collections.abc import Iterable

from .model import WAITING_STATUSES, Job, PendingJob, Repo, Run, Runner, RunnerGroup, RunningJob

# Label prefixes of GitHub's own machines.
HOSTED_PREFIXES = ("ubuntu-", "windows-", "macos-")


def usable_runners(
    repo: Repo,
    org_runners: Iterable[Runner],
    groups: Iterable[RunnerGroup] | None,
    repo_runners: Iterable[Runner],
) -> list[Runner]:
    """The registered runners a repository's jobs may be sent to."""
    usable = list(repo_runners)
    if groups is None:  # the groups could not be read: assume every org runner is open to it
        return usable + list(org_runners)
    open_ids: set[int] = set()
    for group in groups:
        if not repo.private and not group.allows_public:
            continue
        if (
            group.visibility == "all"
            or (group.visibility == "private" and repo.private)
            or (group.visibility == "selected" and repo.name in group.repos)
        ):
            open_ids |= group.runner_ids
    return usable + [runner for runner in org_runners if runner.id in open_ids]


def pending_reason(status: str, labels: tuple[str, ...], runners: Iterable[Runner]) -> str:
    if status in ("waiting", "action_required"):
        return "waiting_approval"
    if status == "pending":
        return "concurrency"
    wanted = {label.lower() for label in labels}
    matching = [runner for runner in runners if wanted <= {label.lower() for label in runner.labels}]
    if not matching:
        if wanted and all(label.startswith(HOSTED_PREFIXES) for label in wanted):
            return "github_hosted"
        return "no_runner"
    online = [runner for runner in matching if runner.online]
    if not online:
        return "runners_offline"
    if all(runner.busy for runner in online):
        return "runners_busy"
    return "idle_runner_available"


def run_entries(
    owner: str, repo: str, run: Run, jobs: Iterable[Job], runners: list[Runner]
) -> tuple[list[PendingJob], list[RunningJob]]:
    pending: list[PendingJob] = []
    running: list[RunningJob] = []
    context = {
        "owner": owner,
        "repo": repo,
        "workflow": run.workflow,
        "branch": run.branch,
        "event": run.event,
        "actor": run.actor,
    }
    for job in jobs:
        if job.status in WAITING_STATUSES:
            pending.append(
                PendingJob(
                    **context,
                    job=job.name,
                    labels=job.labels,
                    state="queued" if job.status == "requested" else job.status,
                    reason=pending_reason(job.status, job.labels, runners),
                    url=job.url,
                    since=job.created_at,
                )
            )
        elif job.status == "in_progress":
            running.append(
                RunningJob(
                    **context,
                    job=job.name,
                    labels=job.labels,
                    runner=job.runner,
                    url=job.url,
                    since=job.started_at or job.created_at,
                )
            )
    # A run can wait before it has any job: show the run itself.
    if not pending and not running and run.status != "in_progress":
        status = "action_required" if run.conclusion == "action_required" else run.status
        state = {"action_required": "approval", "requested": "queued"}.get(status, status)
        reason = {"waiting": "waiting_approval", "action_required": "waiting_approval", "pending": "concurrency"}
        pending.append(
            PendingJob(
                **context,
                job="",
                labels=(),
                state=state,
                reason=reason.get(status, "no_jobs"),
                url=run.url,
                since=run.created_at,
            )
        )
    return pending, running
