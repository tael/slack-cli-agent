"""Merging the bot's settings into the single value claude accepts.

`claude --settings` takes exactly one value, so the bot's base settings, the per-trust-level
overlay and the per-request progress hook have to be merged into one JSON here.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.engine.claude_settings import merge_settings


class Test병합규칙:
    def test_없는_키는_그대로_남는다(self) -> None:
        assert merge_settings({"a": 1}, {"b": 2}) == {"a": 1, "b": 2}

    def test_중첩_사전은_재귀로_합친다(self) -> None:
        합친것 = merge_settings({"permissions": {"deny": ["Bash"]}}, {"permissions": {"defaultMode": "dontAsk"}})
        assert 합친것 == {"permissions": {"deny": ["Bash"], "defaultMode": "dontAsk"}}

    def test_목록은_이어_붙인다(self) -> None:
        """Order carries no meaning in deny, and overwriting drops one side entirely."""
        합친것 = merge_settings({"permissions": {"deny": ["Bash"]}}, {"permissions": {"deny": ["Write"]}})
        assert 합친것["permissions"]["deny"] == ["Bash", "Write"]

    def test_같은_항목은_한_번만_남는다(self) -> None:
        합친것 = merge_settings({"deny": ["Bash", "Write"]}, {"deny": ["Write", "Edit"]})
        assert 합친것["deny"] == ["Bash", "Write", "Edit"]

    def test_사전이_든_목록도_중복을_거른다(self) -> None:
        """Hook groups are dicts, so a set cannot dedupe them."""
        그룹 = {"matcher": "*", "hooks": []}
        assert merge_settings({"h": [그룹]}, {"h": [dict(그룹)]})["h"] == [그룹]

    def test_훅_그룹은_이어_붙인다(self) -> None:
        """Both the operator hook and the progress hook must survive, or progress dies silently."""
        기본 = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "운영자"}]}]}}
        훅 = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "진행"}]}]}}
        assert len(merge_settings(기본, 훅)["hooks"]["PreToolUse"]) == 2

    def test_스칼라는_나중_값이_이긴다(self) -> None:
        assert merge_settings({"m": "a"}, {"m": "b"})["m"] == "b"

    def test_원본을_안_고친다(self) -> None:
        기본 = {"permissions": {"deny": ["Bash"]}}
        merge_settings(기본, {"permissions": {"deny": ["Write"]}})
        assert 기본 == {"permissions": {"deny": ["Bash"]}}

    def test_여러_조각을_왼쪽부터_합친다(self) -> None:
        assert merge_settings({"m": "a"}, {"m": "b"}, {"m": "c"})["m"] == "c"

    def test_빈_조각은_건너뛴다(self) -> None:
        assert merge_settings({}, {"a": 1}, {}) == {"a": 1}

    def test_종류가_다르면_나중_것이_이긴다(self) -> None:
        """A badly written settings file must not make merging raise."""
        assert merge_settings({"a": {"b": 1}}, {"a": [1]})["a"] == [1]


class Test대체되는_키:
    """claude does not concatenate every list: model-selection keys are replaced, not appended.

    Appending would leave the base file's models in a list the trust overlay meant to narrow.
    """

    @pytest.mark.parametrize("키", ["availableModels", "modelPicker", "modelSettings", "fallbackModel"])
    def test_나중_값이_앞을_대체한다(self, 키: str) -> None:
        from slack_cli_agent.engine.claude_settings import merge_settings

        합친것 = merge_settings({키: ["a", "b"]}, {키: ["c"]})
        assert 합친것[키] == ["c"]

    def test_다른_목록은_그대로_이어_붙인다(self) -> None:
        from slack_cli_agent.engine.claude_settings import merge_settings

        합친것 = merge_settings(
            {"permissions": {"deny": ["a"]}}, {"permissions": {"deny": ["b"]}},
        )
        assert 합친것["permissions"]["deny"] == ["a", "b"]


class Test파일을_읽는다:
    def test_없는_파일은_빈_조각이다(self, tmp_path) -> None:
        """A missing operational file must not block startup."""
        from slack_cli_agent.engine.claude_settings import load_settings_file

        assert load_settings_file(tmp_path / "없다.json") == {}

    def test_읽은_내용을_그대로_낸다(self, tmp_path) -> None:
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "s.json"
        path.write_text('{"permissions": {"deny": ["Bash"]}}', encoding="utf-8")
        assert load_settings_file(path) == {"permissions": {"deny": ["Bash"]}}

    def test_깨진_파일은_ConfigError_다(self, tmp_path) -> None:
        """Ignoring it would run without deny and log no failure at all."""
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "s.json"
        path.write_text("json 이 아니다", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_settings_file(path)

    def test_사전이_아니면_ConfigError_다(self, tmp_path) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "s.json"
        path.write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_settings_file(path)


class Test모양이_어긋나면_거부한다:
    """Because a type mismatch lets the later value win, an overlay whose `permissions` is a
    list by mistake would erase the base file's deny, so it is rejected before merging.
    """

    @staticmethod
    def 쓴다(tmp_path, 내용: str):
        path = tmp_path / "s.json"
        path.write_text(내용, encoding="utf-8")
        return path

    @pytest.mark.parametrize("내용", [
        '{"permissions": []}',
        '{"permissions": "dontAsk"}',
        '{"permissions": {"deny": "Bash"}}',
        '{"permissions": {"allow": {"a": 1}}}',
        '{"permissions": {"ask": 1}}',
        '{"hooks": []}',
        '{"hooks": {"PreToolUse": {"matcher": "*"}}}',
        '{"env": []}',
        # null is a type mismatch, not an absent value: merging would erase the base deny.
        '{"permissions": null}',
        '{"permissions": {"deny": null}}',
        '{"hooks": null}',
        '{"env": null}',
    ])
    def test_거부한다(self, tmp_path, 내용: str) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        with pytest.raises(ConfigError):
            load_settings_file(self.쓴다(tmp_path, 내용))

    @pytest.mark.parametrize("내용", [
        '{"permissions": {"deny": ["Bash"], "allow": [], "ask": []}}',
        '{"hooks": {"PreToolUse": [{"matcher": "*"}]}}',
        '{"env": {"A": "1"}}',
        '{"모르는키": 1}',
    ])
    def test_통과한다(self, tmp_path, 내용: str) -> None:
        from slack_cli_agent.engine.claude_settings import load_settings_file

        assert load_settings_file(self.쓴다(tmp_path, 내용))

    def test_어느_키가_문제인지_적는다(self, tmp_path) -> None:
        """Without the key name the operator cannot find it among the many keys in the file."""
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        with pytest.raises(ConfigError, match="deny"):
            load_settings_file(self.쓴다(tmp_path, '{"permissions": {"deny": "Bash"}}'))


class Test기동_뒤_사라진_파일을_거부한다:
    """A settings file deleted after the startup check would let requests run with no deny.

    EngineSettingsCheck only looks at startup, so a later deletion or emptied deny would run
    unconstrained and unlogged; running silently is the worst outcome, so the turn is stopped.
    """

    @staticmethod
    def 쓴다(tmp_path, 내용: str):
        path = tmp_path / "s.json"
        path.write_text(내용, encoding="utf-8")
        return path

    def test_한_번_본_파일이_사라지면_ConfigError_다(self, tmp_path) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.쓴다(tmp_path, '{"permissions": {"deny": ["Bash"]}}')
        load_settings_file(path)
        path.unlink()
        with pytest.raises(ConfigError, match="사라"):
            load_settings_file(path)

    def test_예외에_경로가_적힌다(self, tmp_path) -> None:
        """The operator has to know which file to restore."""
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.쓴다(tmp_path, "{}")
        load_settings_file(path)
        path.unlink()
        with pytest.raises(ConfigError, match=str(path)):
            load_settings_file(path)

    def test_한_번도_없던_파일은_빈_조각_그대로다(self, tmp_path) -> None:
        """A trust-level overlay is normally absent, and a freshly installed bot must start."""
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = tmp_path / "없다.json"
        assert load_settings_file(path) == {}
        assert load_settings_file(path) == {}

    def test_파일_하나만_보고_deny_축소를_막지_않는다(self, tmp_path) -> None:
        """One fragment's empty deny proves nothing: the shared file's deny still ships that turn."""
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.쓴다(tmp_path, '{"permissions": {"deny": ["Bash"]}}')
        load_settings_file(path)
        path.write_text('{"permissions": {"deny": []}}', encoding="utf-8")
        assert load_settings_file(path) == {"permissions": {"deny": []}}

    def test_deny_가_없던_파일은_계속_통과한다(self, tmp_path) -> None:
        """An overlay file holding only hooks must not be required to carry deny."""
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.쓴다(tmp_path, '{"env": {"A": "1"}}')
        load_settings_file(path)
        assert load_settings_file(path) == {"env": {"A": "1"}}

    def test_deny_가_늘어도_통과한다(self, tmp_path) -> None:
        from slack_cli_agent.engine.claude_settings import load_settings_file

        path = self.쓴다(tmp_path, '{"permissions": {"deny": ["Bash"]}}')
        load_settings_file(path)
        path.write_text('{"permissions": {"deny": ["Bash", "Write"]}}', encoding="utf-8")
        assert load_settings_file(path)["permissions"]["deny"] == ["Bash", "Write"]

    def test_기억을_지우면_다시_빈_조각이다(self, tmp_path) -> None:
        """Restarting the bot makes what it sees then the new baseline; tests use it to isolate."""
        from slack_cli_agent.engine.claude_settings import (
            load_settings_file,
            reset_settings_ledger,
        )

        path = self.쓴다(tmp_path, '{"permissions": {"deny": ["Bash"]}}')
        load_settings_file(path)
        path.unlink()
        reset_settings_ledger()
        assert load_settings_file(path) == {}


class Test병합_결과로_deny_소멸을_판정한다:
    """The unit of judgement is the document claude actually receives: judging per file blocks
    a legitimate narrowing and cannot tell narrowing apart from disappearance.
    """

    @staticmethod
    def 쓴다(tmp_path, 이름: str, 내용: str):
        path = tmp_path / 이름
        path.write_text(내용, encoding="utf-8")
        return path

    def test_덧씌움의_deny_만_비면_통과한다(self, tmp_path) -> None:
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        공통 = self.쓴다(tmp_path, "공통.json", '{"permissions": {"deny": ["Bash"]}}')
        덧씌움 = self.쓴다(tmp_path, "덧.json", '{"permissions": {"deny": ["Write"]}}')
        load_merged_settings(공통, 덧씌움)
        덧씌움.write_text('{"permissions": {"deny": []}}', encoding="utf-8")
        assert load_merged_settings(공통, 덧씌움)["permissions"]["deny"] == ["Bash"]

    def test_병합_결과가_비면_ConfigError_다(self, tmp_path) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        공통 = self.쓴다(tmp_path, "공통.json", '{"permissions": {"deny": ["Bash"]}}')
        덧씌움 = self.쓴다(tmp_path, "덧.json", "{}")
        load_merged_settings(공통, 덧씌움)
        공통.write_text('{"permissions": {"deny": []}}', encoding="utf-8")
        with pytest.raises(ConfigError, match="deny"):
            load_merged_settings(공통, 덧씌움)

    def test_예외에_경로가_적힌다(self, tmp_path) -> None:
        """The operator has to know which file to restore."""
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        공통 = self.쓴다(tmp_path, "공통.json", '{"permissions": {"deny": ["Bash"]}}')
        load_merged_settings(공통)
        공통.write_text("{}", encoding="utf-8")
        with pytest.raises(ConfigError, match=str(공통)):
            load_merged_settings(공통)

    def test_조각_집합이_다르면_기준도_다르다(self, tmp_path) -> None:
        """Each trust level is a different document; one shared baseline would trip a level that
        carries no deny of its own."""
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        공통 = self.쓴다(tmp_path, "공통.json", '{"env": {"A": "1"}}')
        소유자 = self.쓴다(tmp_path, "owner.json", '{"permissions": {"deny": ["Bash"]}}')
        일반 = self.쓴다(tmp_path, "general.json", "{}")
        load_merged_settings(공통, 소유자)
        assert load_merged_settings(공통, 일반) == {"env": {"A": "1"}}

    def test_deny_가_는_것은_새_기준이_된다(self, tmp_path) -> None:
        from slack_cli_agent.core.errors import ConfigError
        from slack_cli_agent.engine.claude_settings import load_merged_settings

        공통 = self.쓴다(tmp_path, "공통.json", "{}")
        load_merged_settings(공통)
        공통.write_text('{"permissions": {"deny": ["Bash"]}}', encoding="utf-8")
        load_merged_settings(공통)
        공통.write_text("{}", encoding="utf-8")
        with pytest.raises(ConfigError, match="deny"):
            load_merged_settings(공통)
