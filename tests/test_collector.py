# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import pytest
from conftest import LINUX, Inline, app_accounts

from axirunners_exporter import collector as collector_module
from axirunners_exporter.accounts import token_accounts
from axirunners_exporter.client import ApiError
from axirunners_exporter.collector import Collector
from axirunners_exporter.metrics import History, SnapshotCollector
from tools.fake_github import API, iso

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
    assert world.value("github_api_rate_limit_reset_timestamp_seconds", owner="acme") > 0
    assert world.value("github_api_requests_total", owner="acme", result="fresh") > 0


def finished_series(world, name, **extra):
    return world.value(name, owner="acme", repo="app", workflow="CI", **extra)


def test_history_counts_finished_runs_once(world):
    repo = world.repo()
    world.org.runners.append(world.fake.runner("one", LINUX))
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
    world.repo("app")
    world.repo("web")
    world.fake.failures["/repos/"] = (500, "boom", {})
    world.poll()
    assert world.value("github_exporter_up", owner="acme") == 0


def test_one_broken_repository_is_not_a_broken_account(world):
    world.repo()
    world.fake.failures["/repos/"] = (500, "boom", {})
    world.poll()
    assert world.value("github_exporter_up", owner="acme") == 1
    assert world.value("github_exporter_failed_repos", owner="acme") == 1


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


def test_the_reserve_is_set_by_the_user(world):
    world._collector = Collector(
        world.accounts, History(world.registry, world.clock), world.clock, Inline(), reserve=0.01
    )
    world.registry.register(SnapshotCollector(world._collector.snapshot))
    busy, idle = world.repo("busy"), world.repo("idle")
    world.fake.add_run(busy)
    world.poll()
    world.fake.limit, world.fake.remaining = 5000, 100  # 2%: over the 1% kept back
    world.fake.add_run(busy)
    world.poll()
    world.fake.calls.clear()
    world.poll()
    assert "/repos/acme/idle/actions/runs" in world.paths()
    assert idle.runs == {}


def test_a_refused_permission_is_reported_and_asked_again_later(world):
    repo = world.repo()
    world.org.runners.append(world.fake.runner("org-runner", LINUX))
    repo.runners.append(world.fake.runner("own-runner", LINUX))
    assert [r.name for r in world.poll().runners] == ["org-runner", "own-runner"]

    world.fake.failures["/orgs/acme/actions/runners"] = (403, REFUSED, {})
    world.fake.failures["/repos/acme/app/actions/runners"] = (403, REFUSED, {})
    snapshot = world.poll()
    # Not kept as they were: nobody knows any more whether they are online.
    assert snapshot.runners == ()
    assert snapshot.accounts[0].missing_permissions == ("administration", "organization_self_hosted_runners")
    assert world.value("github_exporter_up", owner="acme") == 1
    assert world.value("github_exporter_missing_permission", owner="acme", permission="administration") == 1
    world.fake.calls.clear()
    world.poll()
    assert not any(path.endswith("actions/runners") for path in world.paths())

    world.fake.failures = {}
    snapshot = world.poll(600)
    assert [r.name for r in snapshot.runners] == ["org-runner", "own-runner"]
    assert snapshot.accounts[0].missing_permissions == ()


def test_a_classic_token_without_the_org_scope_still_sees_jobs(world):
    repo = world.repo()
    world.fake.add_job(repo, world.fake.add_run(repo))
    world.fake.failures["/orgs/acme/actions/runners"] = (403, "You must be an org admin", {})
    snapshot = world.poll()
    assert [p.job for p in snapshot.pending] == ["build"]
    assert snapshot.accounts[0].missing_permissions == ("organization_self_hosted_runners",)


@pytest.mark.parametrize(
    ("path", "status", "up"),
    [
        ("/repos/acme/app/actions/runners", 404, 1),
        ("/repos/acme/app/actions/runners", 403, 1),
        ("/repos/acme/app/actions/runners", 500, 1),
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


def test_a_new_runner_is_placed_in_its_group_at_once(world):
    repo = world.repo()
    first = world.fake.runner("one", ["gpu"])
    world.org.runners.append(first)
    group = world.fake.add_group("acme", "Default", [first])
    world.fake.add_job(repo, world.fake.add_run(repo), labels=LINUX)
    assert [p.reason for p in world.poll().pending] == ["no_runner"]
    second = world.fake.runner("two", LINUX)
    world.org.runners.append(second)
    group["runner_ids"].append(second["id"])
    snapshot = world.poll()
    assert [p.reason for p in snapshot.pending] == ["idle_runner_available"]
    assert [r.group for r in snapshot.runners] == ["Default", "Default"]


def test_a_passing_error_keeps_the_runner_groups(world):
    runner = world.fake.runner("one", LINUX)
    world.org.runners.append(runner)
    world.fake.add_group("acme", "Default", [runner])
    world.poll()
    world.fake.failures["/orgs/acme/actions/runner-groups"] = (502, "bad gateway", {})
    assert [r.group for r in world.poll(600).runners] == ["Default"]


def test_unreadable_jobs_of_a_finished_run_do_not_hide_the_others(world):
    repo = world.repo()
    world.collector  # noqa: B018
    world.clock.now += 10
    broken = world.fake.add_run(repo, "Broken", created=world.clock() + 1)
    world.fake.finish_run(broken)
    fine = world.fake.add_run(repo)
    world.fake.finish_run(fine)
    path = f"/repos/acme/app/actions/runs/{broken['id']}/jobs"
    world.fake.failures[path] = (502, "bad gateway", {})
    world.poll(0)
    world.poll()
    assert world.value("github_workflow_runs_total", owner="acme", repo="app", workflow="CI", conclusion="success") == 1
    counted = {"owner": "acme", "repo": "app", "workflow": "Broken", "conclusion": "success"}
    assert world.value("github_workflow_runs_total", **counted) is None
    world.fake.failures = {}
    world.poll()
    world.poll()
    assert world.value("github_workflow_runs_total", **counted) == 1


def test_unreadable_jobs_of_an_open_run_do_not_hide_the_others(world):
    repo = world.repo()
    broken = world.fake.add_run(repo, "Broken")
    other = world.fake.add_run(repo)
    world.fake.add_job(repo, other)
    world.fake.failures[f"/repos/acme/app/actions/runs/{broken['id']}/jobs"] = (502, "bad gateway", {})
    snapshot = world.poll()
    assert sorted((p.workflow, p.job) for p in snapshot.pending) == [("Broken", ""), ("CI", "build")]
    assert world.value("github_exporter_failed_repos", owner="acme") == 1


@pytest.mark.parametrize("path", ["runs", "runs/{number}/jobs", "runs/{number}", "workflows"])
def test_rate_limit_is_passed_on_from_every_request(world, path):
    repo = world.repo()
    run = world.fake.add_run(repo)
    world.collector  # noqa: B018
    limited = (429, "slow down", {"retry-after": "60"})
    if path == "runs/{number}":
        world.poll()
        del repo.runs[run["id"]]
    world.fake.failures[f"/repos/acme/app/actions/{path.format(number=run['id'])}"] = limited
    world.poll()
    assert world.value("github_exporter_up", owner="acme") == 0


def test_rate_limit_while_counting_a_finished_run(world):
    repo = world.repo()
    world.collector  # noqa: B018
    run = world.fake.add_run(repo)
    world.fake.finish_run(run)
    path = f"/repos/acme/app/actions/runs/{run['id']}/jobs"
    world.fake.failures[path] = (429, "slow down", {"retry-after": "60"})
    world.poll(0)
    assert world.value("github_exporter_up", owner="acme") == 0


def test_the_snapshot_is_built_after_every_worker_stopped(world):
    world.repo("first")
    second = world.repo("second")
    world.fake.add_job(second, world.fake.add_run(second))
    world.fake.failures["/repos/acme/first/actions/runs"] = (429, "slow down", {"retry-after": "60"})
    assert [p.repo for p in world.poll().pending] == ["second"]


def test_an_odd_repository_or_account_does_not_stop_polling(world, caplog):
    world.repo("app")
    world.repo("web")

    def odd(method, url, headers):
        if "/repos/acme/app/actions/runs" in url:
            return 200, {}, b'{"unexpected": 1}'
        return world.fake(method, url, headers)

    world.accounts = token_accounts(("acme",), "t", API, odd, world.clock)
    world.poll()
    assert world.value("github_exporter_failed_repos", owner="acme") == 1
    assert "Traceback" in caplog.text

    def broken(*_args):
        raise ValueError("odd")

    world.collector._refresh_repos = broken
    world.poll()
    assert world.value("github_exporter_up", owner="acme") == 0


def test_a_renamed_repository_is_not_counted_twice(world):
    repo = world.repo()
    world.collector  # noqa: B018
    world.fake.finish_run(world.fake.add_run(repo))
    world.poll(0)
    world.org.repos["renamed"] = world.org.repos.pop("app")
    repo.name = "renamed"
    world.poll(600)
    world.poll()
    total = world.value("github_workflow_runs_total", owner="acme", repo="renamed", workflow="CI", conclusion="success")
    assert total is None


def test_ephemeral_runners_count_under_their_group(world):
    repo = world.repo()
    world.collector  # noqa: B018
    run = world.fake.add_run(repo)
    for name, group in (("pod-abc12", "scale-set"), ("pod-def34", None)):
        job = world.fake.add_job(repo, run, name)
        world.fake.start_job(job, name, group)
        world.fake.finish_job(job)
    world.fake.finish_run(run)
    world.poll(0)
    world.poll()
    jobs = [s for m in world.registry.collect() if m.name == "github_jobs_completed" for s in m.samples]
    assert sorted(s.labels["runner"] for s in jobs) == ["scale-set", "unregistered"]


def test_workflows_are_named_by_the_workflow_not_by_the_run(world):
    repo = world.repo()
    world.fake.add_run(repo, "Deploy", name="Deploy v1.2 by dana")
    world.fake.add_run(repo, "Gone")
    del repo.workflows[".github/workflows/gone.yml"]
    assert sorted(p.workflow for p in world.poll().pending) == ["Deploy", "gone"]
    world.poll()
    assert world.paths().count("/repos/acme/app/actions/workflows") == 1


def test_unreadable_workflow_names_fall_back_to_the_file(world):
    repo = world.repo()
    world.fake.add_run(repo, "Nightly build")
    world.fake.failures["/repos/acme/app/actions/workflows"] = (500, "boom", {})
    assert [p.workflow for p in world.poll().pending] == ["nightly-build"]


def test_rate_limit_on_the_org_runners(world):
    world.fake.failures["/orgs/acme/actions/runners"] = (429, "slow down", {"retry-after": "60"})
    world.poll()
    assert world.value("github_exporter_up", owner="acme") == 0


def test_runs_github_makes_itself_need_no_workflow_list(world):
    repo = world.repo()
    world.fake.add_run(repo, path="dynamic/github-code-scanning/codeql")
    assert [p.workflow for p in world.poll().pending] == ["github-code-scanning/codeql"]
    assert "/repos/acme/app/actions/workflows" not in world.paths()
