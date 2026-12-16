# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import io
import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import build_dashboard
from tools import check_queries, import_local, lint_dashboard

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD = ROOT / "github-runners-dashboard.json"


def test_committed_dashboard_is_what_the_builder_makes(tmp_path):
    assert build_dashboard.main(["--out", str(tmp_path / "d.json")]) == 0
    assert (tmp_path / "d.json").read_text(encoding="utf-8") == DASHBOARD.read_text(encoding="utf-8")


def test_committed_dashboard_passes_lint(capsys):
    assert lint_dashboard.main([str(DASHBOARD)]) == 0
    assert capsys.readouterr().out == ""


def test_lint_finds_problems(tmp_path, capsys):
    source = build_dashboard.DATASOURCE
    target = {"datasource": source, "expr": "github_nothing_total + github_runner_busy", "refId": "A"}
    panel = {"type": "stat", "title": "a", "id": 1, "datasource": source, "targets": [target]}
    broken = {
        "panels": [
            {**panel, "gridPos": {"x": 0, "y": 0, "w": 12, "h": 2}},
            {
                **panel,
                "title": "b",
                "datasource": {"type": "prometheus", "uid": "fixed"},
                "targets": [],
                "gridPos": {"x": 6, "y": 1, "w": 24, "h": 2},
            },
        ]
    }
    path = tmp_path / "broken.json"
    path.write_text(json.dumps(broken))
    assert lint_dashboard.main([str(path)]) == 1
    out = capsys.readouterr().out
    for message in ("duplicate panel id 1", "outside the 24 columns", "b: overlaps a", "not $datasource"):
        assert message in out
    assert "unknown metric github_nothing_total" in out
    assert "github_runner_busy" not in out


def test_lint_usage(capsys, monkeypatch):
    monkeypatch.setattr("sys.argv", ["lint_dashboard.py"])
    assert lint_dashboard.main() == 2
    assert "usage" in capsys.readouterr().err


class Api(BaseHTTPRequestHandler):
    """Prometheus and Grafana, as far as the tools need them."""

    def do_GET(self):
        empty = "empty" in self.path
        self._reply(400 if "broken" in self.path else 200, {"data": {"result": [] if empty else [1]}})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ok = body["dashboard"]["title"] != "refused"
        self._reply(200 if ok else 412, {"url": "/d/x"} if ok else {"message": "no"})

    def _reply(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def api():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()
    thread.join()


def write(tmp_path, *expressions, title="t"):
    targets = [{"expr": expr, "refId": "A"} for expr in expressions]
    path = tmp_path / "d.json"
    path.write_text(json.dumps({"title": title, "panels": [{"title": "p", "targets": targets}, {"title": "row"}]}))
    return str(path)


def test_check_queries(api, tmp_path, capsys):
    assert check_queries.main([write(tmp_path, "up", "empty"), "--prom", api]) == 0
    assert capsys.readouterr().out.splitlines() == ["OK    p [A]: 1 series", "EMPTY p [A]: 0 series"]
    assert check_queries.main([write(tmp_path, "empty"), "--prom", api, "--strict"]) == 1
    assert check_queries.main([write(tmp_path, "broken"), "--prom", api]) == 1
    assert "ERROR p [A]" in capsys.readouterr().out


def test_check_queries_without_prometheus(tmp_path, capsys):
    assert check_queries.main([write(tmp_path, "up"), "--prom", "http://127.0.0.1:1"]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_variables_are_substituted():
    expr = 'rate(x{owner=~"$owner",repo=~"$repo",runner=~"$runner"}[$__range]) $__interval $__rate_interval'
    assert "$" not in check_queries.substitute(expr)


def test_import(api, tmp_path, capsys):
    assert import_local.main([write(tmp_path), "--grafana", api + "/"]) == 0
    assert capsys.readouterr().out.strip() == api + "/d/x"
    assert import_local.main([write(tmp_path, title="refused"), "--grafana", api]) == 1
    assert "412" in capsys.readouterr().err
    assert import_local.main([write(tmp_path), "--grafana", "http://127.0.0.1:1"]) == 1
    assert "import failed" in capsys.readouterr().err


def test_import_closes_the_error_body(monkeypatch, tmp_path):
    body = io.BytesIO(b"denied")

    def refuse(*_args, **_kwargs):
        raise urllib.error.HTTPError("u", 401, "no", {}, body)

    monkeypatch.setattr(import_local.urllib.request, "urlopen", refuse)
    assert import_local.main([write(tmp_path)]) == 1
    assert body.closed
