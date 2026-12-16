# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""An in-memory GitHub API, for the tests and the demo data.

A ``FakeGitHub`` is a transport for ``github_runners_exporter.client.Client``: it answers the endpoints the
exporter calls, with pagination, ETags and rate limit headers.
"""

import hashlib
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime

API = "https://api.github.test"
WEB = "https://github.test"


def iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Repo:
    owner: str
    name: str
    private: bool = True
    pushed_at: float = 0.0
    archived: bool = False
    runners: list[dict] = field(default_factory=list)
    runs: dict[int, dict] = field(default_factory=dict)
    jobs: dict[int, list[dict]] = field(default_factory=dict)
    workflows: dict[str, str] = field(default_factory=dict)  # file -> name


@dataclass
class Org:
    name: str
    is_org: bool = True
    repos: dict[str, Repo] = field(default_factory=dict)
    runners: list[dict] = field(default_factory=list)
    groups: list[dict] = field(default_factory=list)


class FakeGitHub:
    def __init__(self, clock):
        self.clock = clock
        self.orgs: dict[str, Org] = {}
        self.installations: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        # path prefix -> (status, message, extra headers)
        self.failures: dict[str, tuple[int, str, dict]] = {}
        self.limit = 5000
        self.remaining = 5000
        self._next_id = 1000

    # -- building the world ---------------------------------------------------------------------------------------

    def new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def add_org(self, name: str, is_org: bool = True) -> Org:
        self.orgs[name] = org = Org(name, is_org)
        self.installations.append(
            {
                "id": self.new_id(),
                "account": {"login": name, "type": "Organization" if is_org else "User"},
                "suspended_at": None,
            }
        )
        return org

    def add_repo(self, owner: str, name: str, **values) -> Repo:
        self.orgs[owner].repos[name] = repo = Repo(owner, name, **values)
        return repo

    def runner(self, name: str, labels: list[str], online: bool = True, busy: bool = False, os: str = "Linux") -> dict:
        return {
            "id": self.new_id(),
            "name": name,
            "os": os,
            "status": "online" if online else "offline",
            "busy": busy,
            "labels": [{"name": label} for label in labels],
            "version": "2.339.0",
        }

    def add_group(
        self, owner: str, name: str, runners: list[dict], visibility: str = "all", public: bool = False, repos=()
    ) -> dict:
        group = {
            "id": self.new_id(),
            "name": name,
            "visibility": visibility,
            "allows_public_repositories": public,
            "runner_ids": [runner["id"] for runner in runners],
            "repos": list(repos),
        }
        self.orgs[owner].groups.append(group)
        return group

    def add_run(
        self,
        repo: Repo,
        workflow: str = "CI",
        status: str = "queued",
        created: float | None = None,
        conclusion: str | None = None,
        **values,
    ) -> dict:
        created = self.clock() if created is None else created
        number = self.new_id()
        run = {
            "id": number,
            "run_attempt": 1,
            "name": workflow,
            "path": f".github/workflows/{workflow.lower().replace(' ', '-')}.yml",
            "head_branch": "main",
            "event": "push",
            "triggering_actor": {"login": "dana"},
            "status": status,
            "conclusion": conclusion,
            "created_at": iso(created),
            "run_started_at": iso(created),
            "updated_at": iso(created),
            "html_url": f"{WEB}/{repo.owner}/{repo.name}/actions/runs/{number}",
            **values,
        }
        repo.workflows.setdefault(run["path"], workflow)
        repo.runs[number] = run
        repo.jobs[number] = []
        return run

    def add_job(
        self,
        repo: Repo,
        run: dict,
        name: str = "build",
        labels=("self-hosted", "linux"),
        status: str = "queued",
        created: float | None = None,
        **values,
    ) -> dict:
        created = self.clock() if created is None else created
        number = self.new_id()
        job = {
            "id": number,
            "name": name,
            "status": status,
            "conclusion": None,
            "created_at": iso(created),
            "started_at": None,
            "completed_at": None,
            "labels": list(labels),
            "runner_name": None,
            "runner_group_name": None,
            "html_url": f"{run['html_url']}/job/{number}",
            **values,
        }
        repo.jobs[run["id"]].append(job)
        return job

    def start_job(self, job: dict, runner: str, group: str = "Default") -> None:
        job.update(status="in_progress", started_at=iso(self.clock()), runner_name=runner, runner_group_name=group)

    def finish_job(self, job: dict, conclusion: str = "success") -> None:
        job.update(status="completed", conclusion=conclusion, completed_at=iso(self.clock()))

    def finish_run(self, run: dict, conclusion: str = "success") -> None:
        run.update(status="completed", conclusion=conclusion, updated_at=iso(self.clock()))

    # -- answering ------------------------------------------------------------------------------------------------

    def __call__(self, method: str, url: str, headers) -> tuple[int, dict[str, str], bytes]:
        parts = urllib.parse.urlsplit(url)
        path, query = parts.path, dict(urllib.parse.parse_qsl(parts.query))
        self.calls.append((method, path))
        for prefix, (status, message, extra) in self.failures.items():
            if path.startswith(prefix):
                return status, dict(extra), json.dumps({"message": message}).encode()
        if method == "POST" and (match := re.fullmatch(r"/app/installations/(\d+)/access_tokens", path)):
            body = {"token": f"token-{match[1]}", "expires_at": iso(self.clock() + 3600)}
            return 201, {}, json.dumps(body).encode()
        found = self._route(path, query, headers)
        if found is None:
            return 404, {}, b'{"message": "Not Found"}'
        return self._respond(path, query, headers, *found)

    def _installation_org(self, headers) -> Org:
        number = int(headers["Authorization"].rsplit("-", 1)[1])
        login = next(item["account"]["login"] for item in self.installations if item["id"] == number)
        return self.orgs[login]

    def _route(self, path: str, query: dict, headers) -> tuple[str | None, object] | None:
        """``(key, items)`` for a list, ``(None, object)`` for one object."""
        if path == "/meta":
            return None, {}
        if path == "/app/installations":
            return "", self.installations
        if path == "/installation/repositories":
            return "repositories", [_repo_item(r) for r in self._installation_org(headers).repos.values()]
        if match := re.fullmatch(r"/orgs/([^/]+)/(.+)", path):
            return self._org_route(self.orgs.get(match[1]), match[2])
        if match := re.fullmatch(r"/repos/([^/]+)/([^/]+)/actions/(.+)", path):
            org = self.orgs.get(match[1])
            repo = org.repos.get(match[2]) if org else None
            return self._repo_route(repo, match[3], query) if repo else None
        return None

    def _org_route(self, org: Org | None, rest: str) -> tuple[str | None, object] | None:
        if org is None:
            return None
        if rest == "repos":
            return "", [_repo_item(r) for r in org.repos.values()]
        if rest == "actions/runners":
            return "runners", org.runners
        if rest == "actions/runner-groups":
            return "runner_groups", org.groups
        if match := re.fullmatch(r"actions/runner-groups/(\d+)/(runners|repositories)", rest):
            group = next(g for g in org.groups if g["id"] == int(match[1]))
            if match[2] == "runners":
                return "runners", [r for r in org.runners if r["id"] in group["runner_ids"]]
            return "repositories", [{"name": name} for name in group["repos"]]
        return None

    def _repo_route(self, repo: Repo, rest: str, query: dict) -> tuple[str | None, object] | None:
        if rest == "runners":
            return "runners", repo.runners
        if rest == "workflows":
            return "workflows", [{"path": path, "name": name} for path, name in repo.workflows.items()]
        if rest == "runs":
            runs = sorted(repo.runs.values(), key=lambda run: (run["created_at"], run["id"]), reverse=True)
            if wanted := query.get("status"):
                runs = [run for run in runs if wanted in (run["status"], run["conclusion"])]
            return "workflow_runs", runs
        if match := re.fullmatch(r"runs/(\d+)(/jobs)?", rest):
            number = int(match[1])
            if number not in repo.runs:
                return None
            return ("jobs", repo.jobs[number]) if match[2] else (None, repo.runs[number])
        return None

    def _respond(self, path: str, query: dict, headers, key: str | None, items) -> tuple[int, dict[str, str], bytes]:
        response: dict[str, str] = {}
        if key is None:
            body = items
        else:
            size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
            shown = items[(page - 1) * size : page * size]
            if page * size < len(items):
                following = urllib.parse.urlencode({**query, "page": page + 1})
                response["link"] = f'<{API}{path}?{following}>; rel="next"'
            body = shown if not key else {"total_count": len(items), key: shown}
        raw = json.dumps(body).encode()
        etag = f'"{hashlib.sha256(raw).hexdigest()}"'
        if headers.get("If-None-Match") == etag:
            return 304, {**response, **self._rate()}, b""
        self.remaining = max(self.remaining - 1, 0)
        return 200, {**response, **self._rate(), "etag": etag}, raw

    def _rate(self) -> dict[str, str]:
        return {
            "x-ratelimit-limit": str(self.limit),
            "x-ratelimit-remaining": str(self.remaining),
            "x-ratelimit-reset": str(int(self.clock()) + 3600),
        }


def _repo_item(repo: Repo) -> dict:
    return {"name": repo.name, "private": repo.private, "pushed_at": iso(repo.pushed_at), "archived": repo.archived}
