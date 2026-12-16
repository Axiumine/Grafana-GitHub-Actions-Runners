# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import pytest

from github_runners_exporter.model import Repo, Runner, RunnerGroup, parse_job, parse_run
from github_runners_exporter.pending import pending_reason, run_entries, usable_runners


def runner(number=1, labels=("self-hosted", "Linux"), online=True, busy=False):
    return Runner("acme", "", number, f"r{number}", "Linux", online, busy, tuple(labels))


@pytest.mark.parametrize(
    ("status", "labels", "runners", "reason"),
    [
        ("waiting", (), [], "waiting_approval"),
        ("action_required", (), [], "waiting_approval"),
        ("pending", (), [], "concurrency"),
        ("queued", ("gpu",), [runner()], "no_runner"),
        ("queued", ("self-hosted",), [], "no_runner"),
        ("queued", (), [], "no_runner"),
        ("queued", ("ubuntu-latest",), [runner()], "github_hosted"),
        ("queued", ("macos-15",), [], "github_hosted"),
        ("queued", ("self-hosted", "linux"), [runner(online=False)], "runners_offline"),
        ("queued", ("linux",), [runner(busy=True), runner(2, online=False)], "runners_busy"),
        ("queued", ("linux",), [runner(busy=True), runner(2)], "idle_runner_available"),
        ("queued", (), [runner()], "idle_runner_available"),
    ],
)
def test_reason(status, labels, runners, reason):
    assert pending_reason(status, labels, runners) == reason


def group(visibility="all", public=False, repos=(), ids=(1,)):
    return RunnerGroup(9, "g", visibility, public, frozenset(repos), frozenset(ids))


@pytest.mark.parametrize(
    ("private", "groups", "usable"),
    [
        (True, [group()], ["repo", "r1"]),
        (False, [group()], ["repo"]),
        (False, [group(public=True)], ["repo", "r1"]),
        (True, [group("private")], ["repo", "r1"]),
        (False, [group("private", public=True)], ["repo"]),
        (True, [group("selected", repos=["app"])], ["repo", "r1"]),
        (True, [group("selected", repos=["other"])], ["repo"]),
        (True, [], ["repo"]),
        (True, None, ["repo", "r1", "r2"]),
    ],
)
def test_usable_runners(private, groups, usable):
    own = Runner("acme", "app", 5, "repo", "Linux", True, False, ())
    found = usable_runners(Repo("app", private, 0, False), [runner(1), runner(2)], groups, [own])
    assert [r.name for r in found] == usable


def run(status="queued", conclusion=None, **values):
    return parse_run(
        {
            "id": 1,
            "name": "CI",
            "status": status,
            "conclusion": conclusion,
            "created_at": "2026-01-01T00:00:00Z",
            "html_url": "https://github.test/run/1",
            **values,
        }
    )


def job(name, status, **values):
    return parse_job({"name": name, "status": status, "html_url": f"url/{name}", **values})


def test_jobs_split_into_pending_and_running():
    jobs = [
        job("a", "queued", created_at="2026-01-01T00:00:01Z", labels=["x"]),
        job("b", "requested"),
        job("c", "in_progress", started_at="2026-01-01T00:00:02Z", runner_name="r1"),
        job("d", "completed"),
        job("e", "in_progress", runner_name="GitHub Actions 7", runner_group_name="GitHub Actions"),
    ]
    pending, running = run_entries("acme", "app", run("in_progress"), jobs, [runner()])
    assert [(p.job, p.state, p.reason) for p in pending] == [
        ("a", "queued", "no_runner"),
        ("b", "queued", "idle_runner_available"),
    ]
    assert [(r.job, r.runner) for r in running] == [("c", "r1"), ("e", "github-hosted")]
    assert running[0].since - pending[0].since == 1


@pytest.mark.parametrize(
    ("status", "conclusion", "state", "reason"),
    [
        ("queued", None, "queued", "no_jobs"),
        ("requested", None, "queued", "no_jobs"),
        ("waiting", None, "waiting", "waiting_approval"),
        ("pending", None, "pending", "concurrency"),
        ("completed", "action_required", "approval", "waiting_approval"),
    ],
)
def test_run_without_jobs_is_listed_itself(status, conclusion, state, reason):
    (entry,), running = run_entries("acme", "app", run(status, conclusion), [], [])
    assert (entry.job, entry.state, entry.reason, entry.url) == ("", state, reason, "https://github.test/run/1")
    assert running == []


def test_running_run_without_jobs_is_not_pending():
    assert run_entries("acme", "app", run("in_progress"), [], []) == ([], [])


def test_dynamic_runs_are_named_by_path():
    dynamic = run(path="dynamic/dependabot/dependabot-updates", triggering_actor={"login": "bot"})
    assert (dynamic.workflow, dynamic.actor) == ("dependabot/dependabot-updates", "bot")
