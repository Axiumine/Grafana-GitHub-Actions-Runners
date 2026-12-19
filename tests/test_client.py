# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import io
import json
import threading
import typing
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from axirunners_exporter import client as client_module
from axirunners_exporter.client import ApiError, Client, RateLimitedError, urllib_transport

BASE = "https://api.test"


class Script:
    """A transport that answers from a list and records the requests."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, method, url, headers):
        self.requests.append((method, url, dict(headers)))
        status, extra, body = self.answers.pop(0)
        return status, extra, body if isinstance(body, bytes) else json.dumps(body).encode()


def client(script, **values):
    return Client(BASE, lambda: "secret", script, clock=lambda: 1000.0, **values)


def test_sends_the_token_and_reads_the_rate_limit():
    script = Script((200, {"x-ratelimit-remaining": "7", "x-ratelimit-limit": "60"}, {"a": 1}))
    api = client(script)
    assert api.get("/x", dict) == {"a": 1}
    assert script.requests[0][2]["Authorization"] == "Bearer secret"
    assert (api.remaining, api.limit, api.counts["fresh"]) == (7, 60, 1)
    assert api.reset_at is None


def test_reads_when_the_allowance_refills():
    script = Script(
        (200, {"x-ratelimit-remaining": "7", "x-ratelimit-limit": "60", "x-ratelimit-reset": "1700003600"}, {})
    )
    api = client(script)
    api.get("/x", dict)
    assert api.reset_at == 1700003600.0


def test_stops_at_its_own_hourly_limit():
    now = [1000.0]
    script = Script((200, {}, [1]), (200, {}, [2]), (200, {}, [3]))
    api = Client(BASE, lambda: "secret", script, clock=lambda: now[0], max_per_hour=2)
    api.get("/a", list)
    now[0] += 10
    api.get("/b", list)
    with pytest.raises(RateLimitedError, match="own limit of 2 requests per hour") as stopped:
        api.get("/c", list)
    assert stopped.value.retry_at == 1000.0 + 3600
    assert len(script.requests) == 2
    now[0] = 1000.0 + 3600  # the first request is an hour old
    assert api.get("/c", list) == [3]


def test_unchanged_answers_do_not_use_the_own_limit():
    script = Script((200, {"etag": '"1"'}, [1]), (304, {}, b""), (304, {}, b""), (304, {}, b""))
    api = client(script, max_per_hour=2)
    assert [api.get("/x", list) for _ in range(4)] == [[1]] * 4
    assert api.counts == {"fresh": 1, "not_modified": 3, "error": 0}


def test_reuses_the_cached_value_on_304():
    script = Script((200, {"etag": '"1"'}, [1]), (304, {}, b""))
    api = client(script)
    assert api.get("/x", list) == [1]
    assert api.get("/x", list) == [1]
    assert script.requests[1][2]["If-None-Match"] == '"1"'
    assert api.counts == {"fresh": 1, "not_modified": 1, "error": 0}


def test_evicts_the_oldest_cache_entry():
    script = Script(*[(200, {"etag": f'"{n}"'}, [n]) for n in range(3)])
    api = client(script, cache_size=1)
    for path in ("/a", "/b", "/a"):
        api.get(path, list)
    assert "If-None-Match" not in script.requests[2][2]


def test_follows_pages_on_the_same_host_only():
    script = Script(
        (200, {"link": f'<{BASE}/x?page=2>; rel="next", <{BASE}/x?page=9>; rel="last"'}, [1]),
        (200, {"link": '<https://elsewhere.test/x?page=3>; rel="next"'}, [2]),
    )
    assert client(script).get_all("/x", list) == [1, 2]
    assert len(script.requests) == 2


def test_stops_at_max_pages():
    script = Script((200, {"link": f'<{BASE}/x?page=2>; rel="next"'}, [1]))
    assert client(script).get_all("/x", list, max_pages=1) == [1]


@pytest.mark.parametrize(
    ("status", "headers", "message", "retry_at"),
    [
        (403, {"retry-after": "30"}, "slow down", 1030.0),
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-limit": "60", "x-ratelimit-reset": "2000"}, "limit", 2000.0),
        (403, {}, "You have exceeded a secondary rate limit", 1060.0),
        (429, {}, "too many", 1060.0),
    ],
)
def test_rate_limits(status, headers, message, retry_at):
    with pytest.raises(RateLimitedError) as raised:
        client(Script((status, headers, {"message": message}))).get("/x", dict)
    assert raised.value.retry_at == retry_at
    assert raised.value.status == status


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (403, {"message": "Resource not accessible by integration"}, "not accessible"),
        (500, b"<html>broken</html>", "broken"),
        (404, {"nothing": 1}, "nothing"),
        (304, b"", "304"),
    ],
)
def test_errors(status, body, message):
    with pytest.raises(ApiError, match=message) as raised:
        client(Script((status, {}, body))).get("/x", dict)
    assert not isinstance(raised.value, RateLimitedError)


def test_an_answer_that_is_not_json():
    with pytest.raises(ApiError, match="not JSON: <html>"):
        client(Script((200, {}, b"<html>"))).get("/x", dict)


def test_post():
    assert client(Script((201, {}, {"token": "t"}))).post("/x") == {"token": "t"}
    with pytest.raises(ApiError, match="no"):
        client(Script((422, {}, {"message": "no"}))).post("/x")


class Handler(BaseHTTPRequestHandler):
    seen: typing.ClassVar[list] = []

    def do_GET(self):
        Handler.seen.append((self.path, self.headers.get("Authorization")))
        if self.path.startswith("/redirect?to="):
            self.send_response(301)
            self.send_header("Location", self.path.removeprefix("/redirect?to="))
            self.end_headers()
            return
        self.send_response(404 if self.path == "/missing" else 200)
        self.send_header("X-Test", "Yes")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    Handler.seen.clear()
    yield httpd.server_port
    httpd.shutdown()
    httpd.server_close()
    thread.join()


def test_urllib_transport(server):
    base = f"http://127.0.0.1:{server}"
    status, headers, body = urllib_transport("GET", base + "/ok", {})
    assert (status, headers["x-test"], body) == (200, "Yes", b"{}")
    assert urllib_transport("GET", base + "/missing", {})[0] == 404


def test_redirect_drops_the_token_on_another_host(server):
    base = f"http://127.0.0.1:{server}"
    auth = {"Authorization": "Bearer secret"}
    urllib_transport("GET", f"{base}/redirect?to={base}/here", auth)
    urllib_transport("GET", f"{base}/redirect?to=http://localhost:{server}/there", auth)
    assert ("/here", "Bearer secret") in Handler.seen
    assert ("/there", None) in Handler.seen


def test_an_error_whose_body_cannot_be_read(monkeypatch):
    class Broken(io.BytesIO):
        def read(self, *_args):
            raise TimeoutError("timed out")

    def fail(*_args, **_kwargs):
        raise urllib.error.HTTPError("u", 502, "bad", {}, Broken())

    monkeypatch.setattr(client_module._opener, "open", fail)
    with pytest.raises(ApiError, match="timed out") as raised:
        urllib_transport("GET", "http://127.0.0.1:1/", {})
    assert raised.value.status == 502


def test_unreachable():
    with pytest.raises(ApiError) as raised:
        urllib_transport("GET", "http://127.0.0.1:1/", {})
    assert raised.value.status == 0
