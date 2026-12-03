"""Verify CODEOWNERS and resolve individual reviewer eligibility."""

from __future__ import annotations

import base64
import re
from typing import Any
from urllib.parse import quote

if __package__:
    from .github_client import GitHub, GitHubHTTPError
else:
    from github_client import GitHub, GitHubHTTPError  # type: ignore[no-redef]

OWNER_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
WRITE_PERMISSIONS = frozenset({"write", "maintain", "admin"})
OWNER = re.compile(r"@[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)?\Z")


def read_owners(github: GitHub, repo: str, ref: str) -> str:
    tree = github.api(f"repos/{repo}/owner-tree?ref={quote(ref, safe='')}")
    if tree.get("truncated") is not False:
        raise RuntimeError(f"{repo}:{ref}: GitHub returned an incomplete tree while checking CODEOWNERS")
    root = {item["path"]: item for item in tree["tree"]}
    for path in OWNER_PATHS:
        if "/" in path:
            folder, name = path.split("/")
            directory = root.get(folder)
            if directory is None or directory["type"] != "tree":
                continue
            subtree = github.api(f"repos/{repo}/owner-tree/{directory['sha']}")
            if subtree.get("truncated") is not False:
                raise RuntimeError(f"{repo}:{ref}: GitHub returned an incomplete {folder} tree")
            entry = next((item for item in subtree["tree"] if item["path"] == name), None)
        else:
            entry = root.get(path)
        if entry is None:
            continue
        if entry["mode"] not in ("100644", "100755"):
            raise RuntimeError(f"{repo}:{ref}: replace {path} with a regular CODEOWNERS file")
        if entry.get("size", 0) >= 3_000_000:
            raise RuntimeError(f"{repo}:{ref}: {path} exceeds GitHub's CODEOWNERS size limit")
        content = github.api(f"repos/{repo}/owner-blob/{entry['sha']}")
        if content.get("encoding") != "base64":
            raise RuntimeError(f"{repo}:{ref}: {path} has an unsupported encoding")
        try:
            data = base64.b64decode("".join(content["content"].splitlines()), validate=True)
            if len(data) >= 3_000_000:
                raise ValueError("file exceeds GitHub's CODEOWNERS size limit")
            return data.decode("utf-8")
        except ValueError as error:
            raise RuntimeError(f"{repo}:{ref}: verify the size and UTF-8 encoding of {path}") from error
    raise RuntimeError(f"{repo}:{ref}: add an effective CODEOWNERS file")


def compile_pattern(pattern: str) -> re.Pattern[str]:
    # Accept an unambiguous subset of GitHub's gitignore-style patterns.
    if not re.fullmatch(r"[a-zA-Z0-9_./*?+-]+", pattern):
        raise ValueError(f"unsupported pattern {pattern!r}")
    if pattern == "*":
        return re.compile(r"^")
    directory = pattern.endswith("/")
    path = pattern.strip("/")
    parts = path.split("/")
    if not path or any(part in ("", ".", "..") or ("**" in part and part != "**") for part in parts):
        raise ValueError(f"unsupported pattern {pattern!r}")
    prefix = "^" if pattern.startswith("/") or "/" in path else r"(?:^|/)"
    expression = prefix
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part == "**":
            expression += ".*" if last else "(?:[^/]+/)*"
        else:
            expression += "".join({"*": "[^/]*", "?": "[^/]"}.get(char, re.escape(char)) for char in part)
            if not last:
                expression += "/"
    suffix = "/" if directory else r"\Z" if "*" in parts[-1] or "?" in parts[-1] else r"(?:/|\Z)"
    return re.compile(expression + suffix, re.DOTALL)


class CodeOwners:
    def __init__(self, text: str) -> None:
        self.rules: list[tuple[str, re.Pattern[str], frozenset[str]]] = []
        for number, line in enumerate(text.split("\n"), 1):
            line = re.split(r"(?:^|[ \t])#", line, maxsplit=1)[0].strip(" \t\r")
            if not line or line.startswith("#"):
                continue
            pattern, *owners = line.split()
            try:
                matcher = compile_pattern(pattern)
                if any(not OWNER.fullmatch(owner) for owner in owners):
                    raise ValueError("use verifiable @user or @organization/team owners")
            except ValueError as error:
                raise RuntimeError(f"CODEOWNERS line {number}: {error}") from error
            self.rules.append((pattern, matcher, frozenset(owner[1:].lower() for owner in owners)))

    def effective_rules(self) -> list[tuple[str, re.Pattern[str], frozenset[str]]]:
        # Earlier rules cannot win after a universal rule. Later rules must
        # preserve the invariant even for paths the agent may create later.
        effective = []
        seen = set()
        for rule in reversed(self.rules):
            pattern = rule[0]
            if pattern not in seen:
                effective.append(rule)
                seen.add(pattern)
            if pattern == "*":
                return effective
        raise RuntimeError("CODEOWNERS needs a '*' rule covering every path")

    def primary_coverage(self, manager: str, developer: str = "", teams: dict[str, set[str]] | None = None) -> None:
        for pattern, _, owners in self.effective_rules():
            if developer and developer.lower() in owners:
                raise RuntimeError(f"CODEOWNERS pattern {pattern!r} includes the developer @{developer}")
            if manager.lower() in owners:
                continue
            candidates = {owner for owner in owners if "/" in owner}
            if candidates and (teams is None or any(manager.lower() in teams.get(owner, set()) for owner in candidates)):
                continue
            raise RuntimeError(f"CODEOWNERS pattern {pattern!r} must include fallback reviewer @{manager}")

    def verify(self, github: GitHub, repo: str, manager: str, developer: str) -> None:
        self.primary_coverage(manager, developer)
        owners = set().union(*(owners for _, _, owners in self.effective_rules()))
        teams: dict[str, set[str]] = {}
        for owner in sorted(owners):
            if "/" in owner:
                teams[owner] = team_members(github, repo, owner)
                if developer.lower() in teams[owner]:
                    raise RuntimeError(f"CODEOWNERS team @{owner} includes the developer @{developer}")
            else:
                try:
                    permission = github.api(f"repos/{repo}/collaborators/{owner}/permission")["permission"]
                except GitHubHTTPError as error:
                    raise RuntimeError(f"Host could not verify @{owner}'s access to {repo}; check host token Metadata access. {error}") from error
                if permission not in WRITE_PERMISSIONS:
                    raise RuntimeError(f"CODEOWNERS owner @{owner} needs Write access or higher to {repo}")
        self.primary_coverage(manager, developer, teams)

    def owners_for(self, path: str) -> frozenset[str]:
        for _, matcher, owners in reversed(self.rules):
            if matcher.search(path):
                return owners
        return frozenset()


def team_members(github: GitHub, repo: str, owner: str) -> set[str]:
    members = github.items(f"repos/{repo}/owner-team-members/{owner}")
    return {member["login"].lower() for member in members}
