# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""A small GitHub REST client: conditional requests, pagination and rate limits."""

import contextlib
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping

API_VERSION = "2022-11-28"
USER_AGENT = "axirunners-exporter"
TIMEOUT = 20
# The wait after a secondary rate limit that names no time.
DEFAULT_BACKOFF = 60

#: (method, url, headers) -> (status, lower-cased headers, body)
Transport = Callable[[str, str, Mapping[str, str]], tuple[int, dict[str, str], bytes]]


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


class RateLimitedError(ApiError):
    def __init__(self, status: int, message: str, retry_at: float):
        super().__init__(status, message)
        self.retry_at = retry_at


class _SameHostAuth(urllib.request.HTTPRedirectHandler):
    """Follow redirects (renamed repositories) without carrying the token to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and not same_origin(req.full_url, newurl):
            redirected.remove_header("Authorization")
        return redirected


def same_origin(first: str, second: str) -> bool:
    a, b = urllib.parse.urlsplit(first), urllib.parse.urlsplit(second)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


_opener = urllib.request.build_opener(_SameHostAuth)


def _lower(headers) -> dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


def urllib_transport(method: str, url: str, headers: Mapping[str, str]) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, method=method, headers=dict(headers))
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            return response.status, _lower(response.headers), response.read()
    except urllib.error.HTTPError as error:
        try:
            with error:
                return error.code, _lower(error.headers), error.read()
        except (OSError, http.client.HTTPException) as failure:
            raise ApiError(error.code, str(failure)) from failure
    except (OSError, http.client.HTTPException) as error:
        raise ApiError(0, str(error)) from error


class Client:
    def __init__(
        self,
        base_url: str,
        token: Callable[[], str],
        transport: Transport = urllib_transport,
        clock: Callable[[], float] = time.time,
        cache_size: int = 4096,
        max_per_hour: int = 0,
    ):
        self.base_url = base_url
        self._token = token
        self._transport = transport
        self._clock = clock
        self._cache_size = cache_size
        # url -> (etag, parsed value, next url). Only parsed values are kept: the bodies are large.
        self._cache: OrderedDict[str, tuple] = OrderedDict()
        self._lock = threading.Lock()
        self.limit: int | None = None
        self.remaining: int | None = None
        self.reset_at: float | None = None
        # A limit of our own, below GitHub's: requests that count (not the 304 answers) in the last hour. 0 = none.
        self.max_per_hour = max_per_hour
        self._spent: deque[float] = deque()
        self.counts = {"fresh": 0, "not_modified": 0, "error": 0}

    def get(self, path: str, parse: Callable):
        return self._page(self.base_url + path, parse)[0]

    def get_all(self, path: str, parse: Callable, max_pages: int = 50) -> list:
        """Every item of a paginated list; ``parse`` turns one page's JSON into a list."""
        url: str | None = self.base_url + path
        items: list = []
        for _ in range(max_pages):
            if url is None:
                break
            page, url = self._page(url, parse)
            items.extend(page)
        return items

    def post(self, path: str):
        status, _, body = self._send("POST", self.base_url + path, {})
        if status not in (200, 201):
            raise ApiError(status, _message(body))
        return json.loads(body)

    def _count(self, result: str) -> None:
        with self._lock:
            self.counts[result] += 1

    def _reserve(self) -> float | None:
        """Take one of the ``max_per_hour`` requests, or say when the oldest one is an hour old."""
        if not self.max_per_hour:
            return None
        now = self._clock()
        with self._lock:
            while self._spent and self._spent[0] <= now - 3600:
                self._spent.popleft()
            if len(self._spent) >= self.max_per_hour:
                message = f"own limit of {self.max_per_hour} requests per hour reached"
                raise RateLimitedError(0, message, self._spent[0] + 3600)
            self._spent.append(now)
        return now

    def _send(self, method: str, url: str, extra: Mapping[str, str]) -> tuple[int, dict[str, str], bytes]:
        reserved = self._reserve()
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token()}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
            **extra,
        }
        status, response_headers, body = self._transport(method, url, headers)
        if status == 304 and reserved is not None:  # GitHub does not count it, nor do we
            with self._lock, contextlib.suppress(ValueError):
                self._spent.remove(reserved)
        if "x-ratelimit-remaining" in response_headers:
            self.remaining = int(response_headers["x-ratelimit-remaining"])
            self.limit = int(response_headers["x-ratelimit-limit"])
        if "x-ratelimit-reset" in response_headers:
            self.reset_at = float(response_headers["x-ratelimit-reset"])
        if status >= 400:
            self._count("error")
            retry_at = self._retry_at(status, response_headers, body)
            if retry_at is not None:
                raise RateLimitedError(status, _message(body), retry_at)
        return status, response_headers, body

    def _retry_at(self, status: int, headers: Mapping[str, str], body: bytes) -> float | None:
        if status not in (403, 429):
            return None
        if "retry-after" in headers:
            return self._clock() + int(headers["retry-after"])
        if headers.get("x-ratelimit-remaining") == "0":
            return float(headers["x-ratelimit-reset"])
        if status == 429 or b"secondary rate limit" in body.lower():
            return self._clock() + DEFAULT_BACKOFF
        return None

    def _page(self, url: str, parse: Callable) -> tuple:
        with self._lock:
            cached = self._cache.get(url)
        status, headers, body = self._send("GET", url, {"If-None-Match": cached[0]} if cached else {})
        if status == 304 and cached:
            self._count("not_modified")
            with self._lock:
                self._cache[url] = cached
                self._cache.move_to_end(url)
            return cached[1], cached[2]
        if status != 200:
            raise ApiError(status, _message(body))
        self._count("fresh")
        try:
            document = json.loads(body)
        except ValueError:
            raise ApiError(status, f"not JSON: {_message(body)}") from None
        value = parse(document)
        next_url = self._next(headers.get("link", ""))
        if "etag" in headers:
            with self._lock:
                self._cache[url] = (headers["etag"], value, next_url)
                self._cache.move_to_end(url)
                while len(self._cache) > self._cache_size:
                    self._cache.popitem(last=False)
        return value, next_url

    def _next(self, link: str) -> str | None:
        match = re.search(r'<([^>]+)>;\s*rel="next"', link)
        # Never follow a "next" link to another host: the request carries the token.
        if match and same_origin(match.group(1), self.base_url):
            return match.group(1)
        return None


def _message(body: bytes) -> str:
    try:
        return str(json.loads(body)["message"])
    except (ValueError, KeyError, TypeError):
        return body[:200].decode("utf-8", "replace")
