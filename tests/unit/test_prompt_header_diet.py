"""요청마다 붙는 사용자 프롬프트 머리에는 그 요청의 값만 두고, 고정 설명은 시스템 프롬프트에 한 번만 둔다.

이어 묻는 턴마다 머리가 대화 이력에 다시 쌓이므로, 고정 문장이 머리에 있으면 턴 수만큼 반복된다.
"""

from __future__ import annotations

from pathlib import Path

from test_prompt import OWNER

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.learning.apply import LearningApplier
from slack_cli_agent.learning.proposal import LearningProposal
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import (
    OWNER_SELF_RESOLVE,
    CompositionContext,
    ThreadCoordsSection,
    WatchBackgroundSection,
    WatchSection,
)

RULES_MARK = "마지막 줄은 글자 하나도 바꾸지 않는다"
COORDS_HOWTO = "그림이나 파일을 올리는 도구에"
CHANNEL_OWNER = Principal(user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)


def _composer(tmp_path: Path) -> SystemPromptComposer:
    state = tmp_path / "prompts"
    state.mkdir(exist_ok=True)
    return SystemPromptComposer(
        PromptLibrary(state), KnowledgeLoader(tmp_path / "없음.md", tmp_path / "knowledge"),
        [WatchSection(), WatchBackgroundSection(), ThreadCoordsSection()],
    )


def _ctx(**overrides: object) -> CompositionContext:
    base: dict[str, object] = {
        "principal": CHANNEL_OWNER, "channel": "C1", "thread_ts": "1.2", "request_header": True,
        "watch_run_id": "run-1", "watch_out_dir": "/상태/watch-out",
    }
    base.update(overrides)
    return CompositionContext(**base)  # type: ignore[arg-type]


class Test감시_안내_분리:
    def test_머리에는_값이_채워진_실행_줄만_있다(self, tmp_path: Path) -> None:
        composer = _composer(tmp_path)
        header = composer.request_header(_ctx())
        assert '"/상태/watch-out/run-1.out"' in header
        assert "__SCA_WATCH_EXIT__" in header
        assert RULES_MARK not in header

    def test_지킬_것은_시스템_프롬프트에_있다(self, tmp_path: Path) -> None:
        composer = _composer(tmp_path)
        system = composer.compose(_ctx())
        assert RULES_MARK in system
        assert "run-1" not in system

    def test_요청_머리를_안_쓰는_조립은_규칙과_실행_줄을_함께_싣는다(self, tmp_path: Path) -> None:
        composer = _composer(tmp_path)
        system = composer.compose(_ctx(request_header=False))
        assert RULES_MARK in system
        assert '"/상태/watch-out/run-1.out"' in system

    def test_확인_턴에는_규칙도_실행_줄도_없다(self, tmp_path: Path) -> None:
        composer = _composer(tmp_path)
        ctx = _ctx(watch_check=True)
        assert RULES_MARK not in composer.compose(ctx)
        assert "run-1" not in composer.request_header(ctx)

    def test_지문용_조립에도_규칙이_같다(self, tmp_path: Path) -> None:
        """The fingerprint clears the run id; the rules must not hinge on it,
        or a rules edit would not reset open sessions."""
        composer = _composer(tmp_path)
        assert RULES_MARK in composer.compose(_ctx(watch_run_id=""))


class Test좌표_설명_분리:
    def test_머리에는_좌표_값만_있다(self, tmp_path: Path) -> None:
        composer = _composer(tmp_path)
        header = composer.request_header(_ctx())
        assert "[이 대화의 좌표 : channel=C1 thread_ts=1.2]" in header
        assert COORDS_HOWTO not in header

    def test_좌표_쓰는_법은_시스템_프롬프트에_있다(self, tmp_path: Path) -> None:
        composer = _composer(tmp_path)
        assert COORDS_HOWTO in composer.compose(_ctx())

    def test_요청_머리를_안_쓰면_좌표와_설명이_시스템에_함께_있다(self, tmp_path: Path) -> None:
        composer = _composer(tmp_path)
        system = composer.compose(_ctx(request_header=False))
        assert "[이 대화의 좌표 : channel=C1 thread_ts=1.2]" in system
        assert COORDS_HOWTO in system


def test_머리_전체가_예전보다_짧다(tmp_path: Path) -> None:
    composer = _composer(tmp_path)
    header = composer.request_header(_ctx())
    assert len(header.encode("utf-8")) < 1200


def test_소유자_해결_지침에_git_push_문장이_한_번만_있다() -> None:
    """OWNER_NOTE already says it; OWNER_SELF_RESOLVE rides on the same owner turns."""
    assert "git push" not in OWNER_SELF_RESOLVE


class Test학습_문서_머리말:
    def test_학습기가_쓴_머리말은_프롬프트에_안_싣는다(self, tmp_path: Path) -> None:
        learned = tmp_path / "learned"
        LearningApplier(learned, "테스트봇").apply(
            LearningProposal(day="2026-12-01", channel_knowledge={"general": ("배운 것 하나",)}),
        )
        loader = KnowledgeLoader(tmp_path / "없음.md", tmp_path / "knowledge", learned_dir=learned)
        documents, _ = loader.documents("general")
        text = "\n".join(doc.text for doc in documents)
        assert "## 대화에서 배운 것" in text
        assert "날짜와 함께 쌓는다" not in text
        assert "그 줄을 지우면 된다" not in text

    def test_파일에는_머리말이_그대로_남는다(self, tmp_path: Path) -> None:
        learned = tmp_path / "learned"
        LearningApplier(learned, "테스트봇").apply(
            LearningProposal(day="2026-12-01", channel_knowledge={"general": ("배운 것 하나",)}),
        )
        body = next(learned.rglob("*.md")).read_text(encoding="utf-8")
        assert "테스트봇가 대화에서 확인한 것을 날짜와 함께 쌓는다." in body


def test_머리_조립에_OWNER_를_써도_좌표가_없으면_좌표_줄이_없다(tmp_path: Path) -> None:
    composer = _composer(tmp_path)
    header = composer.request_header(CompositionContext(principal=OWNER, request_header=True))
    assert "좌표" not in header
