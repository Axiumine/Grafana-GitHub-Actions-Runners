# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import pytest
from conftest import LINUX, app_accounts

from github_runners_exporter import collector as collector_module
from github_runners_exporter.client import ApiError
from tools.fake_github import iso

REFUSED = "Resource not accessible by integration"


def test_runners_pending_and_running(world):
    repo = world.repo()
    busy, idle = world.fake.runner("one", LINUX, busy=True), world.fake.runner("two", ["gpu"], online=False)
    world.org.runners += [busy, idle]
    world.fake.add_group("acme", "Default", [busy, idle])
    repo.runners.append(world.fake.runner("mine", ["arm"]))
    run = world.fake.add_run(repo, "CI", status="in_progress")
    world.fake.start_job(world.fake.add_job(repo, run, "test", LINUX), "one")
    waiting = world.fake.add_job(repo, run, "build", LINUX)

    snapshot = world.poll()

    assert [(r.name, r.repo, r.group) for r in snapshot.runners] == [
        ("one", "", "Default"),
        ("two", "", "Default"),
        ("mine", "app", ""),
    ]
    assert [(p.job, p.reason, p.url) for p in snapshot.pending] == [("build", "runners_busy", waiting["html_url"])]
    assert [(r.job, r.runner) for r in snapshot.running] == [("test", "one")]
    assert world.value("github_runner_busy", owner="acme", repo="", runner="one") == 1
    assert world.value("github_runner_online", owner="acme", repo="", runner="two") == 0
    assert world.value(
        "github_runner_info",
        owner="acme",
        repo="app",
        runner="mine",
        scope="repository",
        group="",
        os="Linux",
        labels="arm",
        version="2.339.0",
    )
    assert world.value("github_exporter_up", owner="acme") == 1
    assert world.value("github_exporter_repos", owner="acme") == 1
    assert world.value("github_api_rate_limit", owner="acme") == 5000
    assert world.value("github_api_requests_total", owner="acme", result="fresh") > 0


def finished_series(world, name, **extra):
    return world.value(name, owner="acme", repo="app", workflow="CI", **extra)


def test_history_counts_finished_runs_once(world):
    repo = world.repo()
    run = world.fake.add_run(repo)
    job = world.fake.add_job(repo, run, created=world.clock())
    world.poll()
    world.clock.now += 100
    world.fake.start_job(job, "one")
    world.clock.now += 200
    world.fake.finish_job(job)
    world.fake.finish_run(run)
    snapshot = world.poll(0)
    assert snapshot.pending == snapshot.running == ()
    # A new series shows 0 first, then its first observation.
    assert finished_series(world, "github_workflow_runs_total", conclusion="success") == 0
    world.poll()
    assert finished_series(world, "github_workflow_runs_total", conclusion="success") == 1
    assert finished_series(world, "github_jobs_completed_total", runner="one", conclusion="success") == 1
    assert finished_series(world, "github_job_queue_seconds_sum", runner="one") == 130
    assert finished_series(world, "github_job_run_seconds_sum", runner="one") == 200
    world.poll()
    assert finished_series(world, "github_workflow_runs_total", conclusion="success") == 1

    # The same series again: counted on the spot.
    second = world.fake.add_run(repo)
    job = world.fake.add_job(repo, second)
    world.fake.start_job(job, "one")
    world.fake.finish_job(job)
    world.fake.finish_run(second)
    world.poll(0)
    assert finished_series(world, "github_workflow_runs_total", conclusion="success") == 2


def test_history_ignores_what_did_not_run_now(world):
    repo = world.repo()
    old = world.fake.add_run(repo, "Old", created=world.clock() - 500)
    world.fake.finish_run(old)
    world.clock.now += 10
    world.collector  # noqa: B018 -- history starts here
    world.clock.now += 60
    run = world.fake.add_run(repo)
    skipped = world.fake.add_job(repo, run, "skipped")
    world.fake.finish_job(skipped, "skipped")
    carried = world.fake.add_job(repo, run, "carried over")
    world.fake.finish_job(carried)
    carried["completed_at"] = iso(world.clock() - 1000)
    open_job = world.fake.add_job(repo, run, "unfinished")
    assert open_job["completed_at"] is None
    never = world.fake.add_job(repo, run, "never picked up")
    world.fake.finish_job(never, "cancelled")
    world.fake.finish_run(run, "cancelled")
    world.poll(0)
    world.poll()

    assert finished_series(world, "github_workflow_runs_total", conclusion="cancelled") == 1
    assert finished_series(world, "github_jobs_completed_total", runner="none", conclusion="cancelled") == 1
    assert finished_series(world, "github_job_run_seconds_count", runner="none") is None
    assert (
        world.value("github_workflow_runs_total", owner="acme", repo="app", workflow="Old", conclusion="success")
        is None
    )
    jobs = [s for m in world.registry.collect() if m.name == "github_jobs_completed" for s in m.samples]
    assert len(jobs) == 1


def test_recorded_runs_are_bounded(world, monkeypatch):
    monkeypatch.setattr(collector_module, "RECORDED_LIMIT", 1)
    repo = world.repo()
    world.collector  # noqa: B018
    for _ in range(3):
        world.fake.finish_run(world.fake.add_run(repo))
    world.poll(0)
    assert len(world.collector._recorded) == 1


def test_fork_run_waiting_for_approval_stays_pending(world):
    repo = world.repo()
    world.fake.add_run(repo, status="completed", conclusion="action_required")
    world.poll()
    snapshot = world.poll()
    assert [(p.state, p.reason) for p in snapshot.pending] == [("approval", "waiting_approval")]


def test_quiet_repositories_are_polled_rarely(world):
    world.repo("quiet", pushed_at=world.clock() - 10 * 86400)
    path = "/repos/acme/quiet/actions/runs"
    world.poll()
    world.poll()
    assert world.paths().count(path) == 1
    world.poll(600)
    assert world.paths().count(path) == 2


def test_old_unfinished_runs_are_found_and_followed(world):
    repo = world.repo()
    stuck = world.fake.add_run(repo, "Stuck", created=world.clock() - 9 * 86400)
    for number in range(60):
        world.fake.add_run(repo, status="completed", conclusion="success", created=world.clock() - 3600 + number)
    snapshot = world.poll()
    assert [p.workflow for p in snapshot.pending] == ["Stuck"]

    run_path = f"/repos/acme/app/actions/runs/{stuck['id']}"
    jobs_path = run_path + "/jobs"
    world.poll()
    assert run_path not in world.paths()  # checked a moment ago
    assert world.paths().count(jobs_path) == 1  # an old run's jobs are not asked for every time
    world.poll(300)
    assert world.paths().count(run_path) == 1
    assert world.paths().count(jobs_path) == 2

    world.fake.add_job(repo, stuck)
    stuck["status"] = "in_progress"
    snapshot = world.poll(300)
    assert [p.job for p in snapshot.pending] == ["build"]  # a changed run has its jobs read at once

    world.fake.finish_run(stuck, "cancelled")
    assert world.poll().pending == ()


def test_a_deleted_run_is_dropped(world):
    repo = world.repo()
    run = world.fake.add_run(repo)
    world.poll()
    del repo.runs[run["id"]]
    assert world.poll().pending == ()


def test_a_failing_run_lookup_keeps_the_run(world):
    repo = world.repo()
    run = world.fake.add_run(repo)
    world.repo("other")
    world.poll()
    del repo.runs[run["id"]]
    world.fake.failures[f"/repos/acme/app/actions/runs/{run['id']}"] = (502, "bad gateway", {})
    snapshot = world.poll()
    assert len(snapshot.pending) == 1
    assert world.value("github_exporter_failed_repos", owner="acme") == 1
    assert world.value("github_exporter_up", owner="acme") == 1


def test_account_is_down_when_every_repository_fails(world):
    world.repo()
    world.fake.failures["/repos/"] = (500, "boom", {})
    world.poll()
    assert world.value("github_exporter_up", owner="acme") == 0


def test_account_is_down_when_repositories_cannot_be_listed(world):
    world.fake.failures["/orgs/acme/repos"] = (500, "boom", {})
    world.poll()
    assert world.value("github_exporter_up", owner="acme") == 0


def test_rate_limit_stops_polling_until_the_reset(world):
    world.repo()
    reset = int(world.clock()) + 1000
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-limit": "5000", "x-ratelimit-reset": str(reset)}
    for path in ("/repos/acme/app/actions/runners", "/orgs/acme/actions/runner-groups"):
        world.fake.failures = {path: (403, "API rate limit exceeded", headers)}
        world.collector._states.clear()
        world.poll()
        assert world.value("github_exporter_up", owner="acme") == 0
        calls = len(world.fake.calls)
        world.poll()
        assert len(world.fake.calls) == calls
    world.fake.failures = {}
    world.poll(1000)
    assert world.value("github_exporter_up", owner="acme") == 1


def test_rate_limit_while_listing_runs(world):
    world.repo()
    world.fake.failures["/repos/acme/app/actions/runs"] = (429, "slow down", {"retry-after": "60"})
    world.poll()
    assert world.value("github_exporter_up", owner="acme") == 0


def test_low_budget_follows_unfinished_runs_only(world):
    busy, idle = world.repo("busy"), world.repo("idle")
    world.fake.add_run(busy)
    assert idle.runs == {}
    world.poll()
    world.fake.limit, world.fake.remaining = 5000, 100
    world.fake.add_run(busy)  # a fresh answer carries the new rate limit
    world.poll()
    world.fake.calls.clear()
    world.poll()
    assert "/repos/acme/busy/actions/runs" in world.paths()
    assert "/repos/acme/idle/actions/runs" not in world.paths()


def test_missing_permissions_are_reported_once(world):
    world.repo()
    world.fake.failures["/orgs/acme/actions/runners"] = (403, REFUSED, {})
    world.fake.failures["/repos/acme/app/actions/runners"] = (403, REFUSED, {})
    world.poll()
    world.fake.calls.clear()
    snapshot = world.poll(600)
    assert snapshot.accounts[0].missing_permissions == ("administration", "organization_self_hosted_runners")
    assert "/repos/acme/app/actions/runners" not in world.paths()
    assert world.value("github_exporter_up", owner="acme") == 1
    assert world.value("github_exporter_missing_permission", owner="acme", permission="administration") == 1


@pytest.mark.parametrize(
    ("path", "status", "up"),
    [
        ("/repos/acme/app/actions/runners", 404, 1),
        ("/repos/acme/app/actions/runners", 403, 1),
        ("/repos/acme/app/actions/runners", 500, 0),
        ("/orgs/acme/actions/runners", 500, 0),
    ],
)
def test_other_errors_on_runners(world, path, status, up):
    world.repo()
    world.fake.failures[path] = (status, "no", {})
    snapshot = world.poll()
    assert snapshot.accounts[0].missing_permissions == ()
    assert world.value("github_exporter_up", owner="acme") == up


def test_unreadable_groups_open_every_org_runner(world):
    repo = world.repo(private=False)
    world.org.runners.append(world.fake.runner("one", LINUX))
    run = world.fake.add_run(repo)
    world.fake.add_job(repo, run, labels=LINUX)
    world.fake.failures["/orgs/acme/actions/runner-groups"] = (404, "Not Found", {})
    assert [p.reason for p in world.poll().pending] == ["idle_runner_available"]


def test_selected_group(world):
    repo = world.repo()
    runner = world.fake.runner("one", LINUX)
    world.org.runners.append(runner)
    world.fake.add_group("acme", "only others", [runner], visibility="selected", repos=["other"])
    world.fake.add_job(repo, world.fake.add_run(repo), labels=LINUX)
    assert [p.reason for p in world.poll().pending] == ["no_runner"]


def test_repositories_come_and_go(world):
    world.repo("app")
    world.repo("old", archived=True)
    world.poll()
    assert world.value("github_exporter_repos", owner="acme") == 1
    del world.org.repos["app"]
    world.poll(600)
    assert world.value("github_exporter_repos", owner="acme") == 0


def test_app_installation_on_a_user(world, rsa_key):
    world.fake.orgs.clear()
    world.fake.installations.clear()
    world.fake.add_org("sam", is_org=False)
    world.fake.add_repo("sam", "tool", pushed_at=world.clock()).runners.append(world.fake.runner("pi", ["arm"]))
    world.accounts = app_accounts(world.fake, world.clock, rsa_key)
    snapshot = world.poll()
    assert [r.name for r in snapshot.runners] == ["pi"]
    assert not any(path.startswith("/orgs/") for path in world.paths())


def test_keeps_the_last_data_when_accounts_cannot_be_listed(world):
    world.org.runners.append(world.fake.runner("one", LINUX))
    provider = world.accounts
    fail = []

    def accounts():
        if fail:
            raise ApiError(500, "boom")
        return provider()

    world.accounts = accounts
    world.poll()
    fail.append(True)
    snapshot = world.poll()
    assert [r.name for r in snapshot.runners] == ["one"]
    assert world.value("github_exporter_up", owner="acme") == 0
