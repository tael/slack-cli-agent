"""Owner DM bodies for an engine switch and its recovery."""

from __future__ import annotations

from datetime import datetime

from ..core.timezones import KST
from ..session.manager import AUTH_FAILURE_REASON, MODEL_UNSUPPORTED_REASON


def _switch_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, KST).strftime("%m-%d %H:%M")


def switch_dm_body(*, bot_name: str, from_engine: str, to_engine: str,
                   reason: str, detail: str, probe_ok: bool,
                   probe_detail: str, switched_at: float,
                   approved: bool = False) -> str:
    """Owner DM body announcing a switch.

    Distinguishes usage-limit exhaustion from login expiry because the human action
    differs (a limit clears by waiting, a login needs re-login). Before approval the
    reply text equals the switch reason, so the body tells how to approve or reject.
    """
    causes = {AUTH_FAILURE_REASON: "로그인 만료", MODEL_UNSUPPORTED_REASON: "설정 모델 미지원"}
    cause = causes.get(reason, "구독 한도 소진")
    lines = [
        f"*{bot_name} 실행기를 {to_engine} 로 바꿨습니다*",
        "",
        f"- 사유 : {from_engine} {cause}",
        f"- 시각 : {_switch_time(switched_at)} KST",
    ]
    detail = (detail or "").strip()
    if detail:
        lines.append(f"- 원문 : {detail}")
    if probe_ok and approved:
        lines += [
            f"- 전환 확인 : {to_engine} 가 응답합니다",
            "",
            f"이 요청부터 {to_engine} 로 답합니다. {from_engine} 가 돌아오면 자동으로 되돌립니다.",
        ]
        if reason == MODEL_UNSUPPORTED_REASON:
            lines.append(f"{from_engine} 프로필의 모델을 계정이 지원하는 모델로 고쳐야 돌아옵니다.")
        if reason == AUTH_FAILURE_REASON:
            lines.append(f"{from_engine} 는 다시 로그인하거나 토큰을 다시 발급해야 돌아옵니다.")
        lines.append("쓰지 않으려면 `엔진 거부` 를 보내주세요.")
    elif probe_ok:
        lines += [
            f"- 전환 확인 : {to_engine} 가 응답합니다",
            "",
            "지금은 승인 전이라 전환 사유와 똑같이 답합니다.",
            f"{to_engine} 로 답하게 하려면 이 대화에서 `엔진 승인` 을,",
            "쓰지 않으려면 `엔진 거부` 를 보내주세요.",
        ]
    else:
        lines += [
            f"- 전환 확인 실패 : {probe_detail}",
            "",
            f"{to_engine} 도 지금은 쓸 수 없습니다. 복구될 때까지 기다려야 합니다.",
        ]
    return "\n".join(lines)


def recovery_dm_body(*, bot_name: str, primary_engine: str, recovered_at: float) -> str:
    return (
        f"*{bot_name} 실행기를 {primary_engine} 로 되돌렸습니다*\n\n"
        f"- {primary_engine} 가 정상 복귀해 원래 실행기로 답합니다\n"
        f"- 시각 : {_switch_time(recovered_at)} KST"
    )
