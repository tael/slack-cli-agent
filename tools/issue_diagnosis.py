"""Reads the failed attempts of one issue and says which reading fits."""

from __future__ import annotations

from typing import Any

DIAG_MARK = "<!-- sca-attempt-diagnosis: "
FAIL_LINE = "이슈 매니저 시도 실패: "


def diagnose(causes: list[str], prs: list[dict[str, Any]]) -> tuple[str, str]:
    """Which of three readings fits the failed attempts, with the reason."""
    bad = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE"}
    merged = [p["number"] for p in prs if p.get("state") == "MERGED"]
    broken = [
        p["number"] for p in prs if p.get("state") == "OPEN"
        and any(c.get("conclusion") in bad or c.get("state") in bad for c in p.get("statusCheckRollup") or [])
    ]
    if merged:
        nums = ", ".join(f"#{n}" for n in merged)
        return "성공 기준 충족 가능", f"연결 PR {nums} 가 머지됐는데 이슈가 열려 있다. 종결·운영 확인만 남았을 수 있다"
    if broken:
        nums = ", ".join(f"#{n}" for n in broken)
        return "다른 결함", f"연결 PR {nums} 의 검사가 실패했다. 이 이슈 밖의 원인일 수 있다"
    if causes and all(c == "시간 초과" for c in causes):
        return "방법 오류", "매 회차가 시간 안에 끝나지 않았다. 이슈가 한 회차에 비해 크니 나누는 편이 맞다"
    if any(c in ("작업 공간 준비 실패", "실행 오류") for c in causes):
        return "다른 결함", "작업 공간이나 실행 환경이 실패했다. 이슈 내용과 별개의 결함일 수 있다"
    return "방법 오류", "종결이나 PR 없이 회차가 끝났다. 접근이나 성공 기준을 다시 정할 필요가 있다"


def report(sid: str, found: tuple[str, str], causes: list[str], others: int, linked: int) -> list[str]:
    shown = ", ".join(causes) or "없음"
    return [
        f"{DIAG_MARK}{sid} -->",
        f"이슈 매니저 진단: {found[0]}",
        f"근거: {found[1]}",
        f"입력: 실패 기록 {len(causes)}건({shown}), 이슈 댓글 {others}건, 연결 PR {linked}건",
    ]
