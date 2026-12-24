"""An index document's rows leave the fixed prompt and follow the message that asks."""

from __future__ import annotations

from pathlib import Path

import pytest
from application_support import system_composer
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.application import Application
from slack_cli_agent.core.pipeline_compose import compose_turn_prompt
from slack_cli_agent.prompt.cache_boundary import CACHE_BOUNDARY
from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.sections import CompositionContext

ROW = "- Blue Harbor(청록 항구, tide-log·물때표(간조)) → harbor.md"
HEAD = "<!-- priority: high -->\n<!-- rows: on-match -->\n# 색인\n\n## 안내\n- 고정 안내\n\n## 행\n"
INDEX = f"{HEAD}{ROW}\n- 주황 등대(lamp) =\n- 초록 창고(depot)\n"


def _loader(tmp_path: Path, text: str) -> KnowledgeLoader:
    (tmp_path / "_index.md").write_text(text, encoding="utf-8")
    return KnowledgeLoader(tmp_path / "PERSONA.md", tmp_path)


def test_unmarked_document_is_unchanged(tmp_path: Path) -> None:
    text = INDEX.replace("<!-- rows: on-match -->\n", "")
    loader = _loader(tmp_path, text)

    assert loader.knowledge_text("", "Blue Harbor") == text.strip()
    assert loader.matching_index_rows("", "Blue Harbor") == ""


def test_fixed_text_drops_rows_names_the_path_and_ignores_new_rows(tmp_path: Path) -> None:
    fixed = _loader(tmp_path, INDEX).knowledge_text("", "Blue Harbor")

    assert "- 고정 안내" in fixed and str(tmp_path / "_index.md") in fixed
    assert "harbor.md" not in fixed and "주황 등대" not in fixed
    assert _loader(tmp_path, INDEX + "- 새 행(new) → new.md\n").knowledge_text("", "new") == fixed


@pytest.mark.parametrize("prompt", [
    "Blue Harbor 알려줘", "blueharbor는?", "BLUE-HARBOR 봐줘", "청록항구를 찾아", "청록·항구에서",
    "tide log 있어?", "TideLog", "물때표는", "간조가 언제", "harbor 쪽", "청록 얘기",
])
def test_every_name_and_alias_finds_the_row(tmp_path: Path, prompt: str) -> None:
    found = _loader(tmp_path, INDEX).matching_index_rows("", prompt)

    assert ROW in found
    assert "초록 창고" not in found


def test_cap_cuts_word_overlap_only(tmp_path: Path) -> None:
    whole = "".join(f"- 별{i}(beacon) → w{i}.md\n" for i in range(20))
    partial = "".join(f"- 공통 항목{i} → p{i}.md\n" for i in range(20))
    found = _loader(tmp_path, HEAD + partial + whole).matching_index_rows("", "beacon 공통")

    assert found.count("→ w") == 20
    assert found.count("→ p") == 15
    assert "행 5개" in found and "Grep" in found


def test_definition_words_find_the_row_and_stay_out_of_the_prompt(tmp_path: Path) -> None:
    loader = _loader(tmp_path, f"{HEAD}{ROW} :: 밀물 시각을 계산한다\n- 주황 등대(lamp)\n- 초록 창고(depot)\n")

    found = loader.matching_index_rows("", "밀물은 언제야")

    assert found.endswith(ROW)
    assert "계산" not in found
    assert loader.matching_index_rows("", "안녕하세요 반가워") == ""


def test_dot_joined_names_each_find_the_row(tmp_path: Path) -> None:
    row = "- 은빛 부두·sail → pier.md"

    assert row in _loader(tmp_path, f"{HEAD}{row}\n").matching_index_rows("", "sail 알려줘")


@pytest.mark.parametrize("request_header", [False, True])
def test_rows_travel_with_each_turn_outside_the_fingerprint(tmp_path: Path, request_header: bool) -> None:
    profile = write_profile(tmp_path)
    profile.paths.knowledge.mkdir(parents=True, exist_ok=True)
    (profile.paths.knowledge / "_index.md").write_text(INDEX, encoding="utf-8")
    composer = system_composer(Application.from_profile(profile, client=FakeSlackClient()))

    def ctx(prompt: str) -> CompositionContext:
        return CompositionContext(
            principal=Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False),
            channel="C1", channel_slug="general", prompt=prompt, request_header=request_header,
        )

    system = composer.compose(ctx("청록 항구"))
    if request_header:
        assert ROW not in system
        assert ROW in composer.request_header(ctx("청록 항구"))
    else:
        assert ROW in system.split(CACHE_BOUNDARY)[1]
    assert compose_turn_prompt(composer, ctx("청록 항구"), {})[3].count(ROW) == 1
    assert composer.instruction_fingerprint(ctx("청록 항구")) == composer.instruction_fingerprint(ctx("lamp"))
