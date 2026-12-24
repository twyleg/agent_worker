import pytest

from agent_worker.guest.github_review import matches_agent


@pytest.mark.parametrize(
    ("labels", "agent_id", "expected"),
    [
        (["bug"], None, True),
        (["assigned_agent:dev", "bug"], "dev", True),
        (["assigned_agent:dev"], "stable", False),
        (["assigned_agent:dev"], None, False),
        (["assigned_agent:"], None, False),
        (["assigned_agent:dev", "assigned_agent:stable"], "dev", False),
    ],
)
def test_agent_assignments(labels: list[str], agent_id: str | None, expected: bool) -> None:
    assert matches_agent([{"name": label} for label in labels], agent_id) is expected
