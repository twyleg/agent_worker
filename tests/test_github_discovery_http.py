"""Exercise discovery through the real PyGithub Requester and a local HTTP server."""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from github import Auth, Github

from agent_worker.guest import github_client as client
from agent_worker.guest import github_workflow as workflow

Response = tuple[int, dict[str, str], Any]
Responder = Callable[[str, dict[str, list[str]], dict[str, str]], Response]


@contextlib.contextmanager
def server(respond: Responder, request_delay: float = 0) -> Iterator[tuple[client.GitHub, list[dict[str, Any]]]]:
    requests: list[dict[str, Any]] = []
    remaining = 5000

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            nonlocal remaining
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            headers = {key.lower(): value for key, value in self.headers.items()}
            status, response_headers, body = respond(parsed.path, query, headers)
            requests.append({"path": parsed.path, "query": query, "headers": headers, "status": status})
            if status != 304:
                remaining -= 1
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-RateLimit-Limit", "5000")
            self.send_header("X-RateLimit-Remaining", str(remaining))
            self.send_header("X-RateLimit-Reset", str(int(time.time()) + 3600))
            for key, value in response_headers.items():
                self.send_header(key, value)
            self.end_headers()
            if status != 304:
                self.wfile.write(json.dumps(body).encode())

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    github = client.GitHub("synthetic-token")
    github.client.close()
    github.client = Github(
        auth=Auth.Token("synthetic-token"),
        base_url=f"http://127.0.0.1:{cast(ThreadingHTTPServer, http).server_port}",
        retry=0,
        per_page=100,
        seconds_between_requests=request_delay,
    )
    try:
        yield github, requests
    finally:
        github.client.close()
        http.shutdown()
        http.server_close()
        thread.join()


def test_conditional_paginated_discovery_refreshes_each_page_and_preserves_cache_on_error() -> None:
    versions: dict[int, tuple[str, list[dict[str, int]]]] = {1: ('"one"', [{"id": 1}]), 2: ('"two"', [{"id": 2}])}
    fail_page = 0

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        assert path == "/issues"
        assert query["filter"] == ["assigned"] and query["state"] == ["open"] and query["per_page"] == ["100"]
        page = int(query["page"][0])
        if page == fail_page:
            return 500, {}, {"message": "page failed"}
        etag, items = versions[page]
        if headers.get("if-none-match") == etag:
            # GitHub can omit Link on a 304. The client must retain its next page.
            return 304, {"ETag": etag}, None
        response_headers = {"ETag": etag}
        if page == 1:
            response_headers["Link"] = '</issues?filter=assigned&state=open&per_page=100&page=2>; rel="next"'
        return 200, response_headers, items

    with server(respond) as (github, requests):
        assert github.get_assigned_issues() == [{"id": 1}, {"id": 2}]
        assert all("if-none-match" not in request["headers"] for request in requests)
        versions[2] = ('"two-new"', [{"id": 3}])
        assert github.get_assigned_issues() == [{"id": 1}, {"id": 3}]
        assert [request["status"] for request in requests[-2:]] == [304, 200]
        assert requests[-1]["headers"]["if-none-match"] == '"two"'
        assert github.rate_limits is not None
        baseline = github.rate_limits.copy()
        assert github.get_assigned_issues() == [{"id": 1}, {"id": 3}]
        assert [request["status"] for request in requests[-2:]] == [304, 304]
        assert requests[-1]["headers"]["if-none-match"] == '"two-new"'
        assert github.rate_limits == baseline
        assert github.not_modified == 3
        versions[1] = ('"one-new"', [{"id": 4}])
        fail_page = 2
        with pytest.raises(RuntimeError, match="HTTP 500"):
            github.get_assigned_issues()
        fail_page = 0
        assert github.get_assigned_issues() == [{"id": 4}, {"id": 3}]
        # Page 1's new ETag was not committed by the incomplete collection.
        assert requests[-2]["headers"]["if-none-match"] == '"one"'
        github.discovery_cache.clear()
        assert github.get_assigned_issues() == [{"id": 4}, {"id": 3}]
        assert all("if-none-match" not in request["headers"] for request in requests[-2:])


def test_full_cached_terminal_page_can_acquire_another_page() -> None:
    additional = False

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        page = int(query["page"][0])
        if page == 1:
            if headers.get("if-none-match") == '"full"':
                return 304, {"ETag": '"full"'}, None
            return 200, {"ETag": '"full"'}, [{"id": number} for number in range(100)]
        return 200, {}, [{"id": 100}] if additional else []

    with server(respond) as (github, requests):
        assert len(github.get_assigned_issues()) == 100
        additional = True
        assert len(github.get_assigned_issues()) == 101
        assert [request["status"] for request in requests] == [200, 304, 200]


def test_notifications_last_modified_only_for_matching_since_and_dynamic_poll_interval() -> None:
    stamp = "Thu, 24 Dec 2026 21:00:00 GMT"
    interval = 60

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        assert path == "/notifications" and query["all"] == ["true"]
        response_headers = {"Last-Modified": stamp, "X-Poll-Interval": str(interval)}
        if headers.get("if-modified-since") == stamp:
            return 304, response_headers, None
        return 200, response_headers, [{"id": "1", "updated_at": query["since"][0]}]

    with server(respond) as (github, requests):
        since = "2026-12-24T21:00:00Z"
        first = github.get_updated_notifications(since)
        assert github.notification_interval == 60
        interval = 90
        assert github.get_updated_notifications(since) == first
        assert requests[-1]["headers"]["if-modified-since"] == stamp
        assert github.notification_interval == 90
        since = "2026-12-24T21:00:10Z"
        assert github.get_updated_notifications(since) != first
        assert "if-modified-since" not in requests[-1]["headers"]
        assert [request["status"] for request in requests] == [200, 304, 200]


def test_notification_pagination_is_read_only() -> None:
    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        assert path == "/notifications" and query["all"] == ["true"]
        page = int(query["page"][0])
        response_headers = {"X-Poll-Interval": "60"}
        if page == 1:
            response_headers["Link"] = '</notifications?all=true&per_page=100&page=2>; rel="next"'
        return 200, response_headers, [{"id": str(page)}]

    with server(respond) as (github, requests):
        since = "2026-12-24T21:00:00Z"
        assert github.get_updated_notifications(since) == [{"id": "1"}, {"id": "2"}]
        assert [request["query"]["since"] for request in requests] == [[since], [since]]
        assert github.notification_interval == 60


@pytest.mark.parametrize("status", [403, 429])
def test_raw_discovery_rate_limits_share_existing_cooldown(status: int) -> None:
    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        return status, {"Retry-After": "120", "X-Poll-Interval": "90"}, {"message": "secondary rate limit"}

    with server(respond) as (github, requests):
        with pytest.raises(client.RateLimitError):
            github.get_updated_notifications("2026-12-24T21:00:00Z")
        assert github.notification_interval == 90
        assert github.retry_at >= time.time() + 119
        with pytest.raises(client.RateLimitError):
            github.get_assigned_issues()
        assert len(requests) == 1


def test_benchmark_idle_poll_with_eleven_repositories_and_eighteen_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Measure client/worker behavior locally without spending real GitHub quota."""
    repositories = [f"owner/project{number}" for number in range(11)]
    assigned = [
        {
            "id": number,
            "number": number,
            "title": "Task",
            "body": "Implement",
            "state": "open",
            "assignees": [{"login": "developer"}],
            "labels": [],
            "repository": {"full_name": repositories[number % 11]},
        }
        for number in range(1, 19)
    ]
    by_number = {issue["number"]: issue for issue in assigned}
    base_url = ""

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        if path == "/user":
            return 200, {}, {"login": "developer", "id": 42}
        if path == "/issues":
            if headers.get("if-none-match") == '"baseline"':
                return 304, {"ETag": '"baseline"'}, None
            return 200, {"ETag": '"baseline"'}, assigned
        if path == "/notifications":
            return 200, {"X-Poll-Interval": "10"}, []
        repo_match = re.fullmatch(r"/repos/(owner/project\d+)(.*)", path)
        assert repo_match
        repo, suffix = repo_match.groups()
        repo_url = f"{base_url}/repos/{repo}"
        if not suffix:
            return 200, {}, {"id": repositories.index(repo), "url": repo_url, "full_name": repo, "default_branch": "main", "permissions": {"push": True}}
        if suffix == "/branches":
            return 200, {}, [{"name": "main", "protected": True}]
        if suffix == "/pulls" or suffix.endswith("/comments") or suffix.endswith("/timeline"):
            return 200, {}, []
        if re.fullmatch(r"/issues/\d+", suffix):
            issue = by_number[int(suffix.split("/")[-1])]
            return 200, {}, dict(issue, url=f"{repo_url}{suffix}")
        raise AssertionError(path)

    monkeypatch.setattr(workflow, "STATE", tmp_path)
    queue = workflow.Queue(tmp_path / "queue.sqlite3")
    with server(respond, request_delay=float(os.environ.get("AGENT_WORKER_BENCHMARK_REQUEST_DELAY", "0"))) as (github, requests):
        base_url = github.client.requester.base_url
        worker = workflow.Worker({"developer": "developer", "manager": "manager", "repositories": repositories}, github, queue)
        assert worker.config["interval"] == 10
        try:
            with caplog.at_level("INFO", logger=workflow.LOGGER.name):
                start = time.monotonic()
                worker.poll()
                assert github.rate_limits is not None
                initial = (time.monotonic() - start, len(requests), 5000 - github.rate_limits["remaining"])
                assert len(queue.responsibilities()) == 18
                assert len(queue.summary()) == 18
                assert worker.last_reconciliation is None  # Prioritize the newly runnable work.
                start = time.monotonic()
                worker.poll()
                assert github.rate_limits is not None
                reconciliation = (time.monotonic() - start, len(requests) - initial[1], 5000 - github.rate_limits["remaining"] - initial[2])
                assert worker.last_reconciliation is not None
                initial_count = len(requests)
                quota_before = github.rate_limits["remaining"]
                worker.next_responsibility = 0
                worker.notification_polled_at = 0
                start = time.monotonic()
                worker.poll()
                idle = (time.monotonic() - start, len(requests) - initial_count, quota_before - github.rate_limits["remaining"])
            assert idle[1:] == (2, 1)
            assert [request["path"] for request in requests[-2:]] == ["/issues", "/notifications"]
            assert [request["status"] for request in requests[-2:]] == [304, 200]
            assert "collections=0 newly_queued=0" in caplog.text
            print(f"\nLocal benchmark (duration seconds, HTTP requests, simulated quota): initial={initial}, reconciliation={reconciliation}, idle={idle}")
            for record in caplog.records:
                if any(
                    record.message.startswith(prefix)
                    for prefix in ("Responsibility discovery", "Notification discovery", "targeted context", "Full reconciliation")
                ):
                    print(record.message)
        finally:
            queue.db.close()
