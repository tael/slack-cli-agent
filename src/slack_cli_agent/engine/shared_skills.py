"""Skills shipped with the package, exposed to every bot through its own skill directory.

The package copy lives under `assets/skills/<name>`. A bot sees it as a symlink
`StatePaths.skill_files/<name>`, so claude's plugin link, the plan's skill scan
and the preflight symlink check all read it like a bot-owned skill. A real
directory of the same name is the bot's own copy and wins.
"""

from __future__ import annotations

import logging
from pathlib import Path

from ..config.paths import StatePaths

log = logging.getLogger(__name__)

SHARED_SKILLS_DIR = Path(__file__).resolve().parent.parent / "assets" / "skills"

#: Where codex and gemini look for skills, relative to the work directory.
AGENTS_SKILLS_RELATIVE = Path(".agents") / "skills"


def shared_skill_names(source: Path = SHARED_SKILLS_DIR) -> list[str]:
    if not source.is_dir():
        return []
    return sorted(p.name for p in source.iterdir() if (p / "SKILL.md").is_file())


def link_shared_skills(paths: StatePaths, source: Path = SHARED_SKILLS_DIR) -> None:
    names = shared_skill_names(source)
    if not names:
        return
    try:
        paths.skill_files.mkdir(parents=True, exist_ok=True)
    except OSError:
        log.warning("공통 스킬을 둘 자리를 만들지 못했다 : %s", paths.skill_files, exc_info=True)
        return
    for name in names:
        _link_one(paths.skill_files / name, source / name)


def _link_one(link: Path, target: Path) -> None:
    try:
        if link.is_symlink():
            if link.resolve() == target.resolve():
                return
            link.unlink()
        elif link.exists():
            log.info("공통 스킬 %s 는 봇 사본이 있어 연결하지 않는다 : %s", link.name, link)
            return
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        log.warning("공통 스킬 연결 실패 : %s", link, exc_info=True)


def ensure_agents_skills_link(workdir: Path, skill_files: Path) -> None:
    link = workdir / AGENTS_SKILLS_RELATIVE
    try:
        if link.is_symlink():
            if link.resolve() == skill_files.resolve():
                return
            link.unlink()
        elif link.exists():
            log.info("작업 디렉터리의 스킬 자리가 실제 디렉터리라 건드리지 않는다 : %s", link)
            return
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(skill_files, target_is_directory=True)
    except OSError:
        log.warning("작업 디렉터리 스킬 연결 실패 : %s", link, exc_info=True)


def ensure_skill_discovery_link(paths: StatePaths) -> None:
    """Makes claude's discovery path a link to the writable skill directory, then adds the shared skills."""
    paths.skill_files.mkdir(parents=True, exist_ok=True)
    link_shared_skills(paths)
    link = paths.skills / ".claude" / "skills"
    if link.is_symlink():
        if link.resolve() != paths.skill_files.resolve():
            link.unlink()
        else:
            return
    elif link.exists():
        # A real directory here holds someone's skill files. Replacing it
        # would delete them, so it is left alone and only logged.
        log.warning(
            "스킬 탐색 경로가 symlink 가 아니라 실제 디렉터리다 : %s - "
            "봇이 이 자리에 스킬을 쓸 수 없다. 내용을 %s 로 옮기고 이 디렉터리를 지운다",
            link, paths.skill_files,
        )
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(paths.skill_files, target_is_directory=True)
