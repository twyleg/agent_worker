"""Regression tests for the incremental polling path, with no live GitHub access."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from agent_worker.guest import github_workflow as workflow
from test_github_workflow import environment  # noqa: F401
from test_github_reviews import review_environment, local_remote  # noqa: F401


def notification(number: int, kind: str = "Issue", timestamp: str = "2026-12-24T12:00:00Z", thread: str = "1") -> dict[str, Any]:
    resource = "issues" if kind == "Issue" else "pulls"
    return {
        "id": thread,
        "updated_at": timestamp,
        "reason": "assign",
        "repository": {"full_name": "owner/project"},
        "subject": {
            "type": kind,
            "url": f"https://api.github.com/repos/owner/project/{resource}/{number}",
            "latest_comment_url": f"https://api.github.com/repos/owner/project/issues/comments/{number}",
        },
    }


def incremental(worker: workflow.Worker) -> None:
    worker.config.update(interval=10, reconciliation_interval=600, notification_overlap=120)


def test_idle_poll_skips_context_and_independent_notification_schedule(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    incremental(worker)
    worker.poll()
    assigned = Mock(wraps=github.get_assigned_issues)
    notifications = Mock(wraps=github.get_updated_notifications)
    monkeypatch.setattr(github, "get_assigned_issues", assigned)
    monkeypatch.setattr(github, "get_updated_notifications", notifications)
    monkeypatch.setattr(github, "api", Mock(side_effect=AssertionError("unexpected context request")))
    monkeypatch.setattr(github, "items", Mock(side_effect=AssertionError("unexpected repository scan")))
    # Assigned discovery uses items in the fake; capture its response separately.
    assigned.side_effect = lambda: [copy.deepcopy(github.issue)]
    worker.poll()
    assert assigned.call_count == 1
    notifications.assert_not_called()
    worker.next_notification = 0
    worker.poll(force=False)
    assert assigned.call_count == 1
    assert notifications.call_count == 1
    worker.next_notification = 0
    worker.poll()
    assert assigned.call_count == 2 and notifications.call_count == 2


def test_label_transfers_without_notifications(environment: Any, tmp_path: Path) -> None:
    github, default, queue = environment
    incremental(default)
    default.poll()
    other_queue = workflow.Queue(tmp_path / "dev.sqlite3")
    try:
        dev = workflow.Worker(dict(default.config, agent_id="dev"), github, other_queue)
        dev.poll()
        assert other_queue.next() is None
        github.issue["labels"] = [{"name": "assigned_agent:dev"}]
        default.poll()
        dev.poll()
        assert queue.summary()[0]["state"] == "cancelled"
        assert other_queue.next() is not None
        github.issue["labels"].append({"name": "assigned_agent:stable"})
        dev.poll()
        assert other_queue.next() is None
        default.poll()
        assert queue.next() is None
        github.issue["labels"] = [{"name": "assigned_agent:"}]
        default.poll()
        assert queue.next() is None
        github.issue["labels"] = []
        default.poll()
        assert queue.next() is not None
    finally:
        other_queue.db.close()


def test_notifications_deduplicate_and_retry_persistent_investigations(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    incremental(worker)
    worker.poll()
    queue.update(queue.next(), "waiting")
    github.comments[1].append({"id": 40, "body": "Answer", "user": {"login": "manager"}})
    older = notification(1)
    newer = notification(1, timestamp="2026-12-24T12:00:01Z")
    github.notifications = [newer, older]
    worker.next_notification = 0
    original = workflow.collect_context
    monkeypatch.setattr(workflow, "collect_context", Mock(side_effect=RuntimeError("context unavailable")))
    worker.poll()
    assert queue.next() is None
    assert queue.db.execute("SELECT COUNT(*) FROM investigation").fetchone()[0] == 1
    assert queue.db.execute("SELECT COUNT(*) FROM notification").fetchone()[0] == 1
    cursor = queue.polling_value("notification_cursor")
    assert cursor is not None

    # Restart with unread work safely recorded even though the thread is deduplicated.
    monkeypatch.setattr(workflow, "collect_context", original)
    restarted = workflow.Worker(worker.config, github, queue)
    assert restarted.next_notification > 0
    restarted.poll()
    assert queue.next()["id"] == 2
    assert queue.db.execute("SELECT COUNT(*) FROM investigation").fetchone()[0] == 0
    queue.update(queue.next(), "review")
    restarted.next_notification = 0
    fetch = Mock(wraps=original)
    monkeypatch.setattr(workflow, "collect_context", fetch)
    restarted.poll()
    fetch.assert_not_called()
    since = Mock(wraps=github.get_updated_notifications)
    monkeypatch.setattr(github, "get_updated_notifications", since)
    previous = queue.polling_value("notification_cursor")
    restarted.next_notification = 0
    restarted.poll()
    requested = datetime.fromisoformat(since.call_args.args[0].replace("Z", "+00:00"))
    assert previous - 121 <= requested.timestamp() <= previous - 120
    github.comments[1][0]["body"] = "Edited answer"
    github.notifications = [notification(1, timestamp="2026-12-24T12:00:02Z")]
    restarted.next_notification = 0
    restarted.poll()
    assert queue.next()["id"] == 3


def test_failed_notification_batch_does_not_advance_cursor(environment: Any) -> None:
    github, worker, queue = environment
    incremental(worker)
    worker.poll()
    cursor = queue.polling_value("notification_cursor")
    github.notifications = [notification(1), {"id": "invalid"}]
    worker.next_notification = 0
    worker.poll()
    assert queue.polling_value("notification_cursor") == cursor
    assert queue.db.execute("SELECT COUNT(*) FROM notification").fetchone()[0] == 0
    assert queue.db.execute("SELECT COUNT(*) FROM investigation").fetchone()[0] == 0
    assert worker.errors["notifications"]


def test_associated_pr_notification_inherits_issue_labels_and_detects_reopening(environment: Any) -> None:
    github, worker, queue = environment
    incremental(worker)
    worker.config["agent_id"] = "dev"
    github.issue["labels"] = [{"name": "assigned_agent:dev"}]
    github.pull = {
        "number": 2,
        "state": "open",
        "merged_at": None,
        "labels": [{"name": "assigned_agent:stable"}],
        "user": {"login": "developer"},
        "head": {"ref": workflow.branch_name(1), "repo": {"full_name": "owner/project"}},
    }
    worker.poll()
    assert queue.association("owner/project", 1) == 2
    queue.update(queue.next(), "review")
    github.inline.append({"id": 10, "body": "Fix", "path": "file.py", "user": {"login": "manager"}})
    github.notifications = [notification(2, "PullRequest")]
    worker.next_notification = 0
    worker.poll()
    assert queue.next()["kind"] == "issue"
    assert queue.next()["id"] == 2
    queue.update(queue.next(), "review")
    # A close/reopen pair consolidated into one notification still changes the fingerprint.
    github.timeline.extend([{"id": 20, "event": "closed"}, {"id": 21, "event": "reopened"}])
    github.notifications = [notification(1, timestamp="2026-12-24T12:00:01Z")]
    worker.next_notification = 0
    worker.poll()
    assert queue.next()["id"] == 3
    assert worker.current_context(queue.next())["reopened_event"] == "21"


def test_reconciliation_recovers_unnotified_changes_and_missing_association(environment: Any) -> None:
    github, worker, queue = environment
    incremental(worker)
    worker.poll()
    queue.update(queue.next(), "waiting")
    github.comments[1].append({"id": 80, "body": "Missed answer", "user": {"login": "manager"}})
    github.pull = {
        "number": 2,
        "state": "open",
        "merged_at": None,
        "labels": [],
        "user": {"login": "developer"},
        "head": {"ref": workflow.branch_name(1), "repo": {"full_name": "owner/project"}},
    }
    worker.poll()
    assert queue.next() is None
    worker.next_reconciliation = 0
    worker.poll()
    assert queue.next()["id"] == 2
    assert queue.association("owner/project", 1) == 2
    assert queue.polling_value("last_reconciliation") is not None


def test_standalone_review_notification_and_label_revalidation(review_environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue, _ = review_environment
    incremental(worker)
    worker.config["agent_id"] = "dev"
    github.request["labels"] = [{"name": "assigned_agent:stable"}]
    worker.poll()
    assert queue.next() is None
    github.request["labels"] = [{"name": "assigned_agent:dev"}]
    github.notifications = [notification(2, "PullRequest")]
    worker.next_notification = 0
    worker.poll()
    assert queue.next()["kind"] == "review"
    github.request["labels"] = [{"name": "assigned_agent:stable"}]
    reviewer = Mock()
    monkeypatch.setattr(workflow.github_review, "run_review", reviewer)
    worker.execute_review(queue.next())
    reviewer.assert_not_called()
    assert queue.summary()[0]["state"] == "cancelled"


def test_http_polling_benchmark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Compare request counts and timings using PyGithub against a local API server."""
    import json
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    from test_github_client import adapter

    repos = [f"owner/project-{number}" for number in range(11)]
    issues = [
        {
            "id": number,
            "number": number,
            "state": "open",
            "title": f"Task {number}",
            "body": "Implement",
            "repository_url": f"https://api.github.com/repos/{repos[number % len(repos)]}",
            "labels": [],
            "assignees": [{"login": "developer"}],
            "updated_at": "2026-12-24T12:00:00Z",
        }
        for number in range(1, 19)
    ]
    requests: list[tuple[str, int]] = []
    remaining = 5000

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            pass

        def do_GET(self) -> None:
            nonlocal remaining
            path = urlsplit(self.path).path
            base = f"http://127.0.0.1:{server.server_port}"
            status = 200
            if path == "/user":
                body: Any = {"login": "developer", "id": 42}
            elif path == "/issues":
                body = issues
                if self.headers.get("If-None-Match") == '"assigned"':
                    status = 304
            elif path == "/notifications":
                body = []
            else:
                parts = path.split("/")
                repo = "/".join(parts[2:4])
                tail = parts[4:]
                if repo not in repos:
                    status, body = 404, {}
                elif not tail:
                    body = {"full_name": repo, "url": base + path, "default_branch": "main", "permissions": {"push": True}}
                elif tail == ["branches"]:
                    body = [{"name": "main", "protected": True}]
                elif tail == ["pulls"]:
                    body = []
                elif tail[0] == "issues" and len(tail) == 2:
                    body = dict(issues[int(tail[1]) - 1], url=base + path)
                elif tail[0] == "issues" and tail[-1] in ("comments", "timeline"):
                    body = []
                else:
                    status, body = 404, {}
            requests.append((path, status))
            if status != 304:
                remaining -= 1
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-RateLimit-Limit", "5000")
            self.send_header("X-RateLimit-Remaining", str(remaining))
            self.send_header("X-RateLimit-Reset", "2000000000")
            if path == "/issues":
                self.send_header("ETag", '"assigned"')
            if path == "/notifications":
                self.send_header("X-Poll-Interval", "60")
            self.end_headers()
            if status != 304:
                self.wfile.write(json.dumps(body).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    github = adapter(f"http://127.0.0.1:{server.server_port}")
    queue = workflow.Queue(tmp_path / "queue.sqlite3")
    monkeypatch.setattr(workflow, "STATE", tmp_path)
    worker = workflow.Worker(
        {"developer": "developer", "manager": "manager", "interval": 10, "repositories": repos},
        github,
        queue,
    )
    metrics: dict[str, list[tuple[float, int, int]]] = {}

    def record(name: str) -> None:
        operation = getattr(worker, name)

        def measured(*args: Any, **kwargs: Any) -> Any:
            start, count, quota = time.monotonic(), len(requests), remaining
            result = operation(*args, **kwargs)
            metrics.setdefault(name, []).append((time.monotonic() - start, len(requests) - count, quota - remaining))
            return result

        monkeypatch.setattr(worker, name, measured)

    try:
        for name in ("discover_responsibilities", "discover_notifications", "process_investigations", "reconcile"):
            record(name)
        worker.poll()
        assert len(queue.summary()) == 18
        startup_count = len(requests)
        startup_quota = 5000 - remaining
        # Simulate the next due notification request with an advanced since cursor.
        with queue.db:
            queue.set_polling_value("notification_cursor", time.time() - 60)
        worker.next_notification = 0
        start = time.monotonic()
        worker.poll()
        elapsed = time.monotonic() - start
        assert requests[startup_count:] == [("/issues", 304), ("/notifications", 200)]
        assert startup_quota + 1 == 5000 - remaining
        assert github.rate_limits is not None and github.rate_limits["remaining"] == remaining
        assert metrics["process_investigations"][-1][1:] == (0, 0)
        worker.next_reconciliation = 0
        start, count, quota = time.monotonic(), len(requests), remaining
        worker.poll(force=False)
        reconciliation_total = (time.monotonic() - start, len(requests) - count, quota - remaining)
        assert len(queue.summary()) == 18
        print(f"Local benchmark (11 repositories, 18 issues): startup HTTP={startup_count}, simulated quota={startup_quota}")
        for name, measurements in metrics.items():
            for seconds, count, quota in measurements:
                print(f"{name}: {seconds:.4f}s, HTTP={count}, simulated quota={quota}")
        print(f"Idle total: {elapsed:.4f}s, HTTP=2, simulated quota=1")
        print(f"Periodic reconciliation total: {reconciliation_total[0]:.4f}s, HTTP={reconciliation_total[1]}, simulated quota={reconciliation_total[2]}")
    finally:
        github.client.close()
        queue.db.close()
        server.shutdown()
        server.server_close()
        thread.join()


def test_issue_label_change_during_execution_prevents_publication(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    incremental(worker)
    worker.config["agent_id"] = "dev"
    github.issue["labels"] = [{"name": "assigned_agent:dev"}]
    worker.poll()

    def codex(path: Path, *_: Any) -> dict[str, str]:
        (path / "change.txt").write_text("Result")
        github.issue["labels"] = [{"name": "assigned_agent:stable"}]
        return {"status": "ready", "title": "Feature", "message": "Implemented"}

    monkeypatch.setattr(workflow, "run_codex", codex)
    worker.execute(queue.next())
    assert queue.summary()[0]["state"] == "cancelled"
    assert github.posts == []


def test_dynamic_notification_interval_survives_restart(environment: Any) -> None:
    github, worker, queue = environment
    incremental(worker)
    github.notification_poll_interval = 90
    worker.poll()
    deadline = queue.polling_value("notification_due")
    assert deadline >= queue.polling_value("notification_cursor") + 90
    restarted = workflow.Worker(worker.config, github, queue)
    assert restarted.notification_interval == 90
    assert restarted.next_notification == deadline
    calls = Mock(wraps=github.get_updated_notifications)
    github.get_updated_notifications = calls
    restarted.poll()
    calls.assert_not_called()
    restarted.next_notification = 0
    github.notification_poll_interval = 15
    restarted.poll(force=False)
    assert restarted.notification_interval == 15
    assert calls.call_count == 1


def test_reverted_feedback_reactivates_unpublished_job_and_updates_summary(environment: Any) -> None:
    github, worker, queue = environment
    incremental(worker)
    worker.poll()
    first = queue.next()["id"]
    github.comments[1].append({"id": 40, "body": "Temporary answer", "user": {"login": "manager"}})
    github.notifications = [notification(1)]
    worker.next_notification = 0
    worker.poll()
    assert queue.next()["id"] != first
    github.comments[1] = []
    github.notifications = [notification(1, timestamp="2026-12-24T12:00:01Z")]
    worker.next_notification = 0
    worker.poll()
    assert queue.next()["id"] == first
    assert queue.summary()[0]["id"] == first
    queue.update(queue.next(), "waiting")
    assert queue.summary()[0]["state"] == "waiting"


def test_incomplete_responsibility_response_leaves_existing_queue_intact(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    incremental(worker)
    worker.poll()
    original = queue.next()["id"]
    incomplete = dict(github.issue)
    del incomplete["labels"]
    monkeypatch.setattr(github, "get_assigned_issues", lambda: [incomplete])
    with pytest.raises(RuntimeError, match="incomplete assigned issue"):
        worker.poll()
    assert queue.next()["id"] == original
