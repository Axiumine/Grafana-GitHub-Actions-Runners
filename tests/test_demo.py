# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import json
import threading
import urllib.error
import urllib.request

import pytest

from tools import demo
from tools.fake_github import API

NOW = 1_800_000_000.0


@pytest.fixture(scope="module")
def backfilled():
    return demo.backfill(NOW, hours=30, ahead=0.1, step=120)


def test_backfill_shows_every_kind_of_waiting(backfilled):
    assert backfilled.endswith("# EOF\n")
    for reason in ("no_runner", "waiting_approval", "concurrency", "runners_busy", "runners_offline"):
        assert f'reason="{reason}"' in backfilled
    for name in ("github_workflow_runs_total", "github_job_run_seconds_bucket", "github_runner_busy"):
        assert f"\n{name}{{" in backfilled
    assert 'runner="github-hosted"' in backfilled
    assert 'conclusion="failure"' in backfilled


def test_backfill_is_repeatable(backfilled):
    assert demo.backfill(NOW, hours=30, ahead=0.1, step=120) == backfilled


def test_backfill_command(tmp_path, capsys):
    out = tmp_path / "demo.om"
    assert demo.main(["backfill", "--out", str(out), "--hours", "0.1", "--ahead", "0"]) == 0
    assert out.read_text().endswith("# EOF\n")
    assert str(out) in capsys.readouterr().out


def fetch(base, path, method="GET", **headers):
    request = urllib.request.Request(base + path, method=method, headers={"Authorization": "Bearer t", **headers})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, response.headers, json.loads(response.read())


def test_server_answers_over_http():
    httpd, fake, simulation = demo.server(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    stop = threading.Event()
    stepper = threading.Thread(target=demo.advance, args=(simulation, stop, 0.01))
    stepper.start()
    try:
        status, headers, runners = fetch(base, "/orgs/acme-robotics/actions/runners?per_page=2")
        assert (status, len(runners["runners"])) == (200, 2)
        assert headers["link"].startswith(f"<{base}/orgs/")
        assert API not in headers["link"]
        groups = fetch(base, "/orgs/acme-robotics/actions/runner-groups", **{"If-None-Match": "stale"})
        assert groups[0] == 200
        with pytest.raises(urllib.error.HTTPError) as missing:
            fetch(base, "/nothing")
        assert missing.value.code == 404
        missing.value.close()
        installation = fake.installations[0]["id"]
        assert fetch(base, f"/app/installations/{installation}/access_tokens", "POST")[0] == 201
    finally:
        stop.set()
        stepper.join()
        httpd.shutdown()
        httpd.server_close()


def test_advance_steps_until_stopped():
    answers = iter([False, True])

    class Once:
        def wait(self, _seconds):
            return next(answers)

    fake = demo.FakeGitHub(demo.Clock(NOW))
    simulation = demo.Simulation(fake, stuck_at=0)
    fake.remaining = 0
    demo.advance(simulation, Once())
    assert fake.remaining == fake.limit
    assert simulation.stuck_added


def test_serve_command(monkeypatch, capsys):
    def interrupted(_self):
        raise KeyboardInterrupt

    monkeypatch.setattr(demo.ThreadingHTTPServer, "serve_forever", interrupted)
    assert demo.main(["serve", "--port", "0"]) == 0
    assert "fake GitHub API on" in capsys.readouterr().out


@pytest.mark.parametrize(
    "path",
    [
        "/nothing",
        "/orgs/nobody/repos",
        "/orgs/acme-robotics/nothing",
        "/repos/acme-robotics/nothing/actions/runs",
        "/repos/nobody/x/actions/runs",
        "/repos/acme-robotics/web-app/actions/runs/1",
        "/repos/acme-robotics/web-app/actions/nothing",
    ],
)
def test_fake_answers_404(path):
    httpd, fake, _ = demo.server(0)
    httpd.server_close()
    assert fake("GET", API + path, {})[0] == 404


def test_fake_answers_the_reachability_probe():
    assert demo.FakeGitHub(demo.Clock(NOW))("GET", API + "/meta", {})[0] == 200


def test_fake_filters_runs_by_status():
    fake = demo.FakeGitHub(demo.Clock(NOW))
    fake.add_org("o")
    repo = fake.add_repo("o", "r")
    fake.add_run(repo)
    body = json.loads(fake("GET", API + "/repos/o/r/actions/runs?status=waiting", {})[2])
    assert body == {"total_count": 0, "workflow_runs": []}
