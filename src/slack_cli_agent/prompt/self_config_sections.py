"""The sections about this bot's own settings, restart and running code."""

from __future__ import annotations

from pathlib import Path

from ..config.profile import Profile
from .sections import CompositionContext, PromptSection
from .self_lookup import VENV_LOOKUP_NOTE

#: Used when the profile sets no self_restart_caution.
DEFAULT_SELF_RESTART_CAUTION = (
    "서비스 관리자 명령으로 자기 서비스를 내리지 않는다 (지금 턴이 끝나길 기다리며 교착된다)."
)


def _package_dir() -> Path | None:
    """Source dir of this package, or None when it is a copy inside site-packages.

    An editable install resolves to the repository, where a search is cheap; a
    site-packages copy sits under the vendor path guard, so naming it would
    only lead to a blocked search.
    """
    here = Path(__file__).resolve().parents[1]
    if {"site-packages", "dist-packages"} & set(here.parts):
        return None
    return here


#: Words that mark a request as being about the bot's own settings or running
#: code. Matched as substrings of the lowercased message.
_SELF_CONFIG_WORDS = (
    "모델", "설정", "채널", "페르소나", "프롬프트", "프로필", "추론", "재기동", "재시작",
    "배포", "반영", "커밋", "버전", "마커", "model", "effort", "persona", "restart", "deploy",
)


def _profile_source(profile: Profile) -> str:
    if profile.source_file is not None:
        return str(profile.source_file)
    return f"프로필 {profile.name}.json (slack-cli-agent --profile-dir 가 가리키는 디렉터리)"


class SelfConfigSection(PromptSection):
    """The fixed part of the bot's self-configuration guide: where to look and
    how to restart. SelfConfigDetailSection carries the rest.

    Its text never follows the message, so it keeps the prompt cache prefix.

    Not shown on aside turns (postmortem, debug trace, format review): those
    carry no act tools, so the locations would only invite a write that fails.
    """

    def __init__(self, profile: Profile) -> None:
        self._profile = profile

    def applies_to(self, ctx: CompositionContext) -> bool:
        return ctx.is_owner and not ctx.aside

    def render(self, ctx: CompositionContext) -> str:
        profile = self._profile
        marker, _running = profile.paths.apply_requests
        return "\n".join([
            "\n\n# 이 봇 자신의 설정\n",
            (
                "모델, 채널, 페르소나, 프롬프트, 재기동 요청이면 설정 위치 상세가 요청 헤더에 실린다."
                f" 실려 있지 않으면 {_profile_source(profile)} 를 읽는다. 위치를 소유자에게 되묻지 않는다.\n"
            ),
            (
                f"- 재기동 : {profile.self_restart_caution or DEFAULT_SELF_RESTART_CAUTION}"
                f" printf '%s\\n%s\\n%s\\n' \"$(date +%s)\" \"$TURN_ID\" \"<변경 요약>\" > {marker}"
                " 로 apply-request 마커를 쓰고 턴을 끝낸다. 감독(supervisor)이 턴이 끝난 뒤"
                " 점검하고 재기동한 다음 결과를 DM 으로 보낸다"
            ),
        ])


class SelfConfigDetailSection(PromptSection):
    """Tells the owner's turn where this bot's own settings live.

    The profile file sits outside the state dir, so a turn that searches only
    there cannot find settings like the model.

    With a request header it rides only a message about the bot
    (_SELF_CONFIG_WORDS). Without one it is part of the system prompt, which
    must not differ from message to message, so it is always there.
    """

    def __init__(self, profile: Profile, model_id_note: str = "") -> None:
        self._profile = profile
        self._model_id_note = model_id_note

    def applies_to(self, ctx: CompositionContext) -> bool:
        if not ctx.is_owner or ctx.aside:
            return False
        if not ctx.request_header:
            return True
        prompt = ctx.prompt.lower()
        return any(word in prompt for word in _SELF_CONFIG_WORDS)

    def render(self, ctx: CompositionContext) -> str:
        profile = self._profile
        paths = profile.paths
        source = _profile_source(profile)
        lines = [
            "\n\n# 이 봇 자신의 설정 위치\n",
            "소유자가 이 봇의 모델, 채널 설정, 페르소나를 바꾸라고 하면 아래 파일을 직접 고친다.",
            "위치를 소유자에게 되묻지 않는다.\n",
            (
                f"- 봇 전체 모델 : {source} 의 primary_engine.model 과 model_owner."
                f" 지금 값은 {profile.primary_engine.model or '미지정'} 이다. 재기동해야 반영된다"
            ),
            (
                f"- 채널별 모델과 추론 강도 : {paths.channels} 의 채널 항목 model, effort."
                " 턴마다 다시 읽으므로 재기동이 필요 없다"
            ),
            f"- 채널 설정 : {paths.channels}",
            f"- 페르소나 : {paths.persona}. PERSONA.md 는 턴마다 다시 읽으므로 재기동이 필요 없다",
            f"- 프롬프트 덮어쓰기 : {paths.prompts}",
            (
                f"- {paths.root / 'engine'} 아래는 엔진 권한 설정이라 쓰기가 막혀 있다."
                " settings 와 hooks 는 읽을 수 있고, 이름에 env 가 든 파일과 gemini-home 만"
                " 비밀값이라 읽기도 막혀 있다. 모델 설정은 거기 없다"
            ),
            (
                f"- 지금 떠 있는 코드의 커밋 : 턴을 처리하는 워커는 {paths.boot_record('worker')},"
                f" 슬랙 이벤트를 받는 인그레스는 {paths.boot_record('ingress')} 의 head."
                " started_at 이 재기동 요청보다 뒤여야 새로 뜬 프로세스의 기록이고, dirty 가 true 면"
                " 커밋되지 않은 수정이 섞여 떴다. 설치된 패키지 파일은 디스크 내용이라"
                " 떠 있는 프로세스가 적재한 코드와 다를 수 있다"
            ),
        ]
        if (code_dir := _package_dir()) is not None:
            lines.append(
                f"- 이 봇의 코드 : {code_dir}. 설정을 언제 읽는지, 재기동이 필요한지는"
                f" 이 경로의 코드에서 찾는다. 가상환경(venv) 안을 훑지 않는다{VENV_LOOKUP_NOTE}"
            )
        if self._model_id_note:
            lines.append(f"- {self._model_id_note}")
        return "\n".join(lines)
