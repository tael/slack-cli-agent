"""Preflight: skill directory names that Claude Code cannot keep apart."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import ClassVar

from .check import CheckResult, PreflightCheck, PreflightContext

#: Claude Code turns every other character of a plugin skill's directory name
#: into "-", so two same-length non-ASCII names become one id and only one of
#: them is listed (docs/skill-ids.md).
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def plugin_id(name: str) -> str:
    return _UNSAFE.sub("-", name)


class SkillIdCheck(PreflightCheck):
    name: ClassVar[str] = "skill_ids"

    def run(self, ctx: PreflightContext) -> CheckResult:
        root = ctx.profile.paths.skill_files
        if not root.is_dir():
            return CheckResult(ok=True, detail="스킬 설치 자리가 없다")
        by_id: dict[str, list[str]] = defaultdict(list)
        for entry in sorted(root.iterdir()):
            if entry.name.startswith(".") or not (entry / "SKILL.md").exists():
                continue
            by_id[plugin_id(entry.name)].append(entry.name)
        bad = [
            f"{skill_id} : {', '.join(names)}"
            for skill_id, names in by_id.items()
            if any(_UNSAFE.search(name) for name in names)
        ]
        if bad:
            return CheckResult(
                ok=False, fatal=False,
                detail="스킬 디렉터리 이름에 영문·숫자·.-_ 밖의 글자가 있다. 엔진이 '-' 로 바꿔 등록해 같은 id 끼리 "
                "하나만 목록에 남는다. 영문 이름으로 바꾼다 : " + "; ".join(bad),
            )
        return CheckResult(ok=True, detail="스킬 이름 점검 통과")
