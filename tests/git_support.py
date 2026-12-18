from __future__ import annotations

from pathlib import Path


def git_admin_prefixes(repo: Path) -> tuple[str, ...]:
    """Paths holding the git administrative files of `repo`, when they sit outside it.

    In a linked worktree `.git` is a file pointing at `<main>/.git/worktrees/<name>`, so a read of
    HEAD lands outside the checkout and the audit hook below rejects it.
    """
    entry = repo / ".git"
    if not entry.is_file():
        return ()
    try:
        text = entry.read_text(encoding="utf-8")
    except OSError:
        return ()
    pointer = next((line for line in text.splitlines() if line.startswith("gitdir:")), None)
    if pointer is None:
        return ()
    admin = Path(pointer.removeprefix("gitdir:").strip())
    if not admin.is_absolute():
        admin = (repo / admin).resolve()
    return (str(admin), str(admin.parents[1]))
