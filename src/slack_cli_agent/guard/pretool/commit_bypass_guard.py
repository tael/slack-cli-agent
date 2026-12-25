"""PreToolUse guard: skipping the commit checks, or shipping code that was never committed, denies.

The comment, identifier and type checks run in three places that read
different trees: the pre-commit hook under ``.beads/hooks`` (working tree), the
pre-push gate (committed tree) and CI (tree merged with main). CI is the
authority -- main is protected and a pull request cannot merge without it. The
hook is what keeps a violation from reaching the bot that runs this checkout,
which CI cannot do because the bot boots from a local tree, so each way of
getting code into the running bot without the hook is a hole, not a shortcut.
This guard closes the ones that exist:

- ``--no-verify`` (and ``git commit -n``) tells git to skip the hook.
- ``core.hooksPath`` pointed elsewhere (via ``git -c``, ``git config`` or the
  ``GIT_CONFIG_*`` env pairs) leaves the hook installed but unused.
- ``git commit-tree`` writes a commit object with no hook in the path at all.
- deleting, moving, truncating or un-executing the hook file disarms it while
  leaving the commit command innocent.
- ``SKIP_PREPUSH_TESTS`` switches the pre-push gate (tools/prepush-tests.sh)
  off as a whole, so a push that was never tested reaches CI. A person at a
  terminal still has the variable; a bot turn does not.

One more hole does not involve git at all: a turn edits the
checkout, writes the apply-request marker, and the supervisor restarts the bot
on a working tree that was never committed. The restart report then flags the
applied commit as carrying working-tree changes (supervisor._commit_line) --
running code that exists in no commit, that no hook checked and that no review
can see. So a marker write is denied while the install checkout has tracked
changes.

Edits to the hook file itself (Write/Edit) are deliberately left alone: the
hook is version-controlled, so adding a check there is normal work that shows
up in a diff. Only the destructive shell forms deny.

There is no escape hatch. Every deny here has a correct path that takes one
more command (fix the violation, commit, stash), and an env var that waves the
guard through would be another hole.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

from slack_cli_agent.reliability.gitcheckout import git_in, head_and_dirty, install_root

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "commit_bypass_guard"

#: Where the package sits, for finding the checkout the running bot uses.
PACKAGE_DIR = HOOK_SCRIPT.parents[2]

#: Overrides the checkout whose tracked changes block a marker write. Set by
#: the tests; in production the checkout is found from the package location.
REPO_ENV = "COMMIT_BYPASS_GUARD_REPO"

#: Tool inputs that name a path instead of a command.
_PATH_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")

_GIT = r"(?:^|[;&|(`]|\$\()\s*(?:\w+=\S*\s+)*(?:sudo\s+|env\s+(?:\w+=\S*\s+)*)?git\b"

#: ``--no-verify`` on any git subcommand.
_NO_VERIFY = re.compile(_GIT + r"[^;&|]*?--no-verify\b")

#: The ``-n`` short form is no-verify only on ``git commit`` (``git push -n`` is
#: a dry run), so it is read from the parsed words rather than the raw line.
_COMMAND_PREFIXES = frozenset({"sudo", "env"})
_GIT_VALUE_OPTIONS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix", "--attr-source"}
)
_COMMIT_VALUE_OPTIONS = frozenset(
    {
        "--message",
        "--file",
        "--author",
        "--date",
        "--template",
        "--reuse-message",
        "--reedit-message",
        "--fixup",
        "--squash",
        "--trailer",
        "--cleanup",
        "--pathspec-from-file",
    }
)
#: Short commit options whose value is the rest of the word or the next word.
_COMMIT_VALUE_FLAGS = frozenset("mFCct")
#: Short commit options whose optional value is only ever attached.
_COMMIT_ATTACHED_FLAGS = frozenset("uS")

#: An assignment to core.hooksPath, not a read of it. ``git config
#: core.hooksPath`` with no value prints the setting and is left alone.
_HOOKS_PATH_SET = re.compile(
    r"core\.hooksPath\s*=|core\.hooksPath[ \t]+[^\s;&|]|--unset[^;&|]*core\.hooksPath",
    re.IGNORECASE,
)
_HOOKS_PATH_ENV = re.compile(r"GIT_CONFIG_(?:KEY|VALUE)_\d+\s*=", re.IGNORECASE)

#: An assignment of the push gate's off switch, bare, exported or through env.
_SKIP_PREPUSH = re.compile(r"(?:^|[\s;&|(])SKIP_PREPUSH_TESTS=")

_COMMIT_TREE = re.compile(_GIT + r"[^;&|]*?\bcommit-tree\b")

#: A hook path under either hook directory, in a command that would remove,
#: replace, truncate or un-execute it.
_HOOK_PATH = re.compile(r"(?:\.beads|\.git)/hooks/[A-Za-z0-9._-]*")
#: ``sed`` only counts with in-place editing; ``sed -n 1,80p`` just reads.
_HOOK_DESTRUCTIVE = re.compile(
    r"\b(?:rm|mv|chmod|truncate|install|ln|unlink)\b|>\s*\S*(?:\.beads|\.git)/hooks/"
    r"|\btee\b|\bsed\b(?=[^;&|]*\s(?:-[A-Za-z]*i|--in-place))"
)

#: The marker file name a turn writes to ask the supervisor for a restart.
MARKER_NAME = "apply-request"
_MARKER_WRITE = re.compile(
    r"(?:>>?[ \t]*\S*" + MARKER_NAME + r"\b)"
    r"|(?:\b(?:tee|cp|mv|touch|install)\b[^;&|]*" + MARKER_NAME + r"\b)"
    r"|(?:\bwrite_text\b[^;&|]*" + MARKER_NAME + r"\b)"
)

_DENY_NO_VERIFY = (
    "`--no-verify`(`git commit -n`) 로 커밋 검사를 건너뛰려 했다. 주석·식별자·타입 검사는 "
    "이 훅에서만 강제되므로 건너뛴 커밋은 아무도 검사하지 않는다. 검사가 내 변경과 무관한 "
    "기존 위반으로 실패하면 그 위반을 고쳐 커밋하거나 실패 출력을 그대로 소유자에게 보고한다."
)

_DENY_HOOKS_PATH = (
    "`core.hooksPath` 를 바꿔 커밋 검사를 피하려 했다. 훅 경로는 저장소 설정 그대로 둔다. "
    "워크트리가 본 트리의 훅을 받아서 생기는 문제면 경로를 상대경로 `.beads/hooks` 로 두고, "
    "검사 자체를 끄지 않는다."
)

_DENY_SKIP_PREPUSH = (
    "`SKIP_PREPUSH_TESTS` 로 푸시 전 단위 시험 게이트를 통째로 끄려 했다. 게이트는 CI 가 볼 "
    "깨끗한 내보내기 트리에서 시험을 돌려 푸시 뒤에 드러날 실패를 미리 막는다. 끄면 그 실패가 "
    "PR 체크에서야 보인다. 게이트가 실패하면 실패한 시험을 고쳐 다시 푸시하고, 내 변경과 무관한 "
    "실패면 실패 출력을 그대로 소유자에게 보고한다."
)

_DENY_COMMIT_TREE = (
    "`git commit-tree` 는 훅을 거치지 않고 커밋 객체를 만든다. `git commit` 으로 커밋한다."
)

_DENY_HOOK_TAMPER = (
    "훅 파일({path})을 지우거나 바꿔 커밋 검사를 무력화하려 했다. 훅에 검사를 더하는 편집은 "
    "그대로 하면 되고, 삭제·이동·실행권한 제거·덮어쓰기는 하지 않는다."
)

_COMMIT_FIRST = (
    "지금 커밋되지 않은 변경이 있는 상태에서 재기동 마커를 쓰려 했다. 마커를 쓰면 감독이 "
    "작업 트리 그대로 기동해서, 어떤 커밋에도 없고 pre-commit 검사도 거치지 않은 코드가 "
    "돌게 된다. 먼저 변경을 커밋하고 푸시한 다음 마커를 쓴다. 이번 기동에 넣지 말 변경이면 "
    "`git stash` 로 빼고 쓴다."
)


def _commit_args(words: list[str]) -> list[str]:
    """The words after ``git ... commit``, or empty for any other command."""
    rest = iter(words)
    for word in rest:
        if word == "git":
            break
        if word not in _COMMAND_PREFIXES and "=" not in word:
            return []
    for word in rest:
        if word in _GIT_VALUE_OPTIONS:
            next(rest, None)
        elif not word.startswith("-"):
            return list(rest) if word == "commit" else []
    return []


def _has_short_no_verify(args: list[str]) -> bool:
    rest = iter(args)
    for word in rest:
        if word == "--":
            break
        if word in _COMMIT_VALUE_OPTIONS:
            next(rest, None)
        if word.startswith("--") or not word.startswith("-"):
            continue
        for index, flag in enumerate(word[1:], start=1):
            if flag == "n":
                return True
            if flag in _COMMIT_VALUE_FLAGS:
                if index == len(word) - 1:
                    next(rest, None)
                break
            if flag in _COMMIT_ATTACHED_FLAGS:
                break
    return False


def _commits_with_short_no_verify(command: str) -> bool:
    outer, substituted = hookkit.split_substitutions(command.replace("\\\n", ""))
    for segment in hookkit.split_segments(hookkit.strip_heredocs(outer)):
        if _has_short_no_verify(_commit_args(hookkit.words(segment))):
            return True
    return any(_commits_with_short_no_verify(inner) for inner in substituted)


def hooks_bypass(command: str) -> tuple[str, str] | None:
    """(rule id, deny text) when the command skips the commit hook, else None."""
    if _NO_VERIFY.search(command) or _commits_with_short_no_verify(command):
        return ("no_verify", _DENY_NO_VERIFY)
    if _HOOKS_PATH_SET.search(command) or _HOOKS_PATH_ENV.search(command):
        return ("hooks_path", _DENY_HOOKS_PATH)
    if _SKIP_PREPUSH.search(command):
        return ("skip_prepush", _DENY_SKIP_PREPUSH)
    if _COMMIT_TREE.search(command):
        return ("commit_tree", _DENY_COMMIT_TREE)
    # Per segment: `cat hook | tee /tmp/x` has the hook and tee in different commands.
    for segment in hookkit.split_segments(command):
        hook_path = _HOOK_PATH.search(segment)
        if hook_path and _HOOK_DESTRUCTIVE.search(segment):
            return ("hook_tamper", _DENY_HOOK_TAMPER.format(path=hook_path.group(0)))
    return None


def checkout() -> Path | None:
    """The git checkout the running bot loads its code from, or None."""
    override = os.environ.get(REPO_ENV)
    if override:
        return Path(override)
    return install_root(PACKAGE_DIR)


def dirty_files(root: Path) -> list[str]:
    """Tracked paths with uncommitted changes in `root` (empty when git can't say)."""
    runner = git_in(root)
    head, dirty = head_and_dirty(runner)
    if not head or not dirty:
        return []
    status = runner(["status", "--porcelain", "--untracked-files=no"]) or ""
    # "XY path": the two status columns, then the path. Strip rather than slice
    # a fixed width -- git drops the leading space in some porcelain lines.
    return [line[2:].strip() for line in status.splitlines() if line[2:].strip()]


def marker_write(call: hookkit.Call) -> bool:
    """True when this call writes the apply-request marker."""
    if call.tool_name == "Bash":
        return bool(_MARKER_WRITE.search(str(call.tool_input.get("command", ""))))
    if call.tool_name in _PATH_TOOLS:
        path = str(call.tool_input.get("file_path") or call.tool_input.get("notebook_path") or "")
        return Path(path).name == MARKER_NAME
    return False


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.tool_name == "Bash":
        command = str(call.tool_input.get("command", ""))
        hit = hooks_bypass(command)
        if hit is not None:
            return hookkit.GuardResult(deny=hit[1], rule_id=hit[0], match=command[:200])
    if not marker_write(call):
        return None
    root = checkout()
    if root is None:
        return None
    changed = dirty_files(root)
    if not changed:
        return None
    listed = ", ".join(changed[:5]) + (" 외" if len(changed) > 5 else "")
    return hookkit.GuardResult(
        deny=f"{_COMMIT_FIRST}\n미커밋 변경 : {listed}",
        rule_id="dirty_apply",
        match=listed[:200],
    )


def main() -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main())
