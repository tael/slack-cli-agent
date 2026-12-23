"""In-memory stand-in for the `gh issue` commands the tools run."""

from __future__ import annotations

import json
from typing import Any


class GhError(OSError):
    def __init__(self, stderr: str) -> None:
        super().__init__("gh 실패")
        self.stderr = stderr


class FakeGh:
    def __init__(self, fail_on: str = "") -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        self.fail_on = fail_on

    def add(self, number: int, title: str, body: str = "", state: str = "OPEN") -> None:
        self.issues[number] = {"title": title, "body": body, "state": state, "labels": [], "comments": []}

    @property
    def writes(self) -> list[list[str]]:
        return [c for c in self.calls if c[1] in ("create", "comment")]

    def __call__(self, cmd: list[str]) -> str:
        self.calls.append(cmd)
        if self.fail_on and self.fail_on in " ".join(cmd):
            raise GhError("HTTP 502")
        assert cmd[0] == "issue"
        verb = cmd[1]
        if verb == "list":
            assert cmd[cmd.index("--state") + 1] == "all"
            return json.dumps([
                {"number": number, "title": issue["title"], "state": issue["state"]}
                for number, issue in self.issues.items()
            ])
        if verb == "create":
            number = max(self.issues, default=900) + 1
            self.add(number, cmd[cmd.index("--title") + 1], cmd[cmd.index("--body") + 1])
            self.issues[number]["labels"] = [cmd[cmd.index("--label") + 1]]
            return f"https://github.com/owner/repo/issues/{number}\n"
        issue = self.issues[int(cmd[2])]
        if verb == "view":
            return json.dumps({"body": issue["body"], "comments": [{"body": c} for c in issue["comments"]]})
        issue["comments"].append(cmd[cmd.index("--body") + 1])
        return ""
