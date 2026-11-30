"""Bundled engine settings template and the command that installs it.

Settings are operational files absent from the repo; without them the engine runs with an
empty fragment and no permissions.deny applies. These tests check that the template passes
load_settings_file shape validation and that deny survives the merge.

The original runtime/bot-settings*.json must not be reused: its PreToolUse hook calls
progress_hook.py at a fixed path with no args, while this version attaches a progress hook
per request, so both would run.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.claude import progress_hook_settings
from slack_cli_agent.engine.claude_settings import load_settings_file, merge_settings

_REPO = Path(__file__).resolve().parents[2]
_ASSET_DIR = _REPO / "src" / "slack_cli_agent" / "assets" / "engine"

_SPEC = importlib.util.spec_from_file_location(
    "install_settings", _REPO / "tools" / "install-settings.py"
)
assert _SPEC and _SPEC.loader
install_settings = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(install_settings)

공통 = "settings-claude.json"
일반 = "settings-claude.general.json"
소유자 = "settings-claude.owner.json"
신뢰 = "settings-claude.trusted.json"
운영자전권 = "settings-claude.operator_full.json"

#: 도구를 막지 않는 덧씌움 셋 — 공통 파일의 Bash/Edit/Write/NotebookEdit
#: 비차단을 그대로 둔다. 전면 차단은 general 하나뿐이다.
_비차단_덧씌움 = (소유자, 신뢰, 운영자전권)


class Test본보기내용:
    @pytest.mark.parametrize("이름", [공통, 일반, 소유자, 신뢰, 운영자전권])
    def test_모양_검증을_통과한다(self, 이름: str) -> None:
        """빈 조각(`{}`)도 모양 검증은 통과해야 한다 — load_settings_file 이
        아니라 파일 자체가 유효한 JSON 객체인지 본다."""
        assert isinstance(load_settings_file(_ASSET_DIR / 이름), dict)

    def test_공통_파일에는_도구_전면_차단이_없다(self) -> None:
        """공통 파일은 owner·trusted·operator_full 에도 걸린다. 여기에 Bash 를
        넣으면 소유자가 아무 도구도 못 쓴다."""
        deny = load_settings_file(_ASSET_DIR / 공통)["permissions"]["deny"]
        assert not {"Bash", "Edit", "Write", "NotebookEdit"} & set(deny)

    def test_일반_덧씌움은_도구_넷만_막는다(self) -> None:
        본보기 = load_settings_file(_ASSET_DIR / 일반)
        assert 본보기 == {
            "permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit", "Read(~/.claude/**)"]}
        }

    @pytest.mark.parametrize("이름", _비차단_덧씌움)
    def test_도구를_막지_않는_덧씌움은_도구_넷을_안_막는다(self, 이름: str) -> None:
        """owner·trusted·operator_full 덧씌움은 전면 차단 넷(Bash/Edit/Write/
        NotebookEdit) 을 추가로 막지 않는다 — 막으면 각자의 설계 의도(오너
        전권, 이름으로 이미 열린 도구)가 깨진다."""
        본보기 = load_settings_file(_ASSET_DIR / 이름)
        deny = set((본보기.get("permissions") or {}).get("deny") or [])
        assert not {"Bash", "Edit", "Write", "NotebookEdit"} & deny

    def test_오너_덧씌움은_자격증명류만_막는다(self) -> None:
        """gaps_D 3절 — 오너는 Bash/Edit/Write 전부 열리되 자격증명 경로만
        deny. 공통 파일이 이미 ssh/aws/config/claude/Library/mcp.json/
        *credentials*/.env* 를 막으므로, 여기는 공통이 놓치는 자격증명류
        (키체인, *api*key*, *token* 파일, secret* 파일) 만 보탠다."""
        deny = load_settings_file(_ASSET_DIR / 소유자)["permissions"]["deny"]
        assert any("Keychain" in 항목 for 항목 in deny)
        assert any("token" in 항목 for 항목 in deny)
        assert any("secret" in 항목 for 항목 in deny)

    def test_신뢰와_운영자전권_덧씌움은_claude_디렉터리만_막는다(self) -> None:
        """Blocking ~/.claude reads in the common layer would also block the owner's session
        records and memory (an overlay cannot remove a deny), so it lives in the non-owner overlays."""
        for 이름 in (신뢰, 운영자전권):
            assert load_settings_file(_ASSET_DIR / 이름) == {
                "permissions": {"deny": ["Read(~/.claude/**)"]}
            }

    def test_claude_디렉터리는_소유자만_읽고_자격증명은_모두_막는다(self) -> None:
        공통본 = load_settings_file(_ASSET_DIR / 공통)
        공통deny = 공통본["permissions"]["deny"]
        assert "Read(~/.claude/**)" not in 공통deny
        assert "Read(~/.claude/.credentials.json)" in 공통deny
        for 이름 in (일반, 신뢰, 운영자전권):
            합본 = merge_settings(공통본, load_settings_file(_ASSET_DIR / 이름))
            assert "Read(~/.claude/**)" in 합본["permissions"]["deny"]
        소유자합본 = merge_settings(공통본, load_settings_file(_ASSET_DIR / 소유자))
        assert "Read(~/.claude/**)" not in 소유자합본["permissions"]["deny"]
        assert "Read(~/.claude/.credentials.json)" in 소유자합본["permissions"]["deny"]

    def test_훅을_두지_않는다(self) -> None:
        """진행 훅은 요청마다 엔진이 붙인다. 본보기에 훅을 두면 한 턴에 둘이
        실행된다."""
        for 이름 in (공통, 일반, 소유자, 신뢰, 운영자전권):
            assert "hooks" not in load_settings_file(_ASSET_DIR / 이름)

    def test_조직_고유값이_없다(self) -> None:
        """설치물이라 사람 이름이 든 홈 경로가 박히면 안 된다."""
        for 이름 in (공통, 일반, 소유자, 신뢰, 운영자전권):
            assert "/Users/" not in (_ASSET_DIR / 이름).read_text(encoding="utf-8")


class Test권한경로표기:
    def test_홈_아래는_물결로_적는다(self) -> None:
        표기 = install_settings.permission_path(Path("/home/u/.shinji"), Path("/home/u"))
        assert 표기 == "~/.shinji"

    def test_홈_밖은_두겹_빗금_절대경로다(self) -> None:
        표기 = install_settings.permission_path(Path("/srv/shinji"), Path("/home/u"))
        assert 표기 == "//srv/shinji"


class Test설치:
    def test_상태_디렉터리에_본보기_다섯_개를_만든다(self, tmp_path: Path) -> None:
        만든것, 건너뛴것 = install_settings.install(tmp_path / ".shinji", home=tmp_path)
        assert [p.name for p in 만든것] == [공통, 일반, 신뢰, 소유자, 운영자전권]
        assert 건너뛴것 == []

    def test_이미_있는_파일을_덮지_않는다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        (상태 / "engine").mkdir(parents=True)
        운영물 = 상태 / "engine" / 공통
        운영물.write_text('{"permissions": {"deny": ["Read(//etc/**)"]}}', encoding="utf-8")
        만든것, 건너뛴것 = install_settings.install(상태, home=tmp_path)
        assert 운영물 in 건너뛴것
        assert 운영물 not in 만든것
        assert json.loads(운영물.read_text(encoding="utf-8"))["permissions"]["deny"] == [
            "Read(//etc/**)"
        ]

    def test_자리표시자가_상태_경로로_바뀐다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        deny = load_settings_file(상태 / "engine" / 공통)["permissions"]["deny"]
        assert "Read(~/.shinji/credentials.json)" in deny
        assert not any(install_settings.PLACEHOLDER in 항목 for 항목 in deny)

    def test_모르는_엔진은_거부한다(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            install_settings.install(tmp_path / ".shinji", engine="codex", home=tmp_path)


class Test합친결과:
    def test_일반_요청은_도구_넷이_막힌다(self, tmp_path: Path) -> None:
        """엔진이 실제로 하는 합침과 같은 순서로 본다 - 공통, 수준별 덧씌움,
        요청별 진행 훅."""
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        합친것 = merge_settings(
            load_settings_file(상태 / "engine" / 공통),
            load_settings_file(상태 / "engine" / 일반),
            progress_hook_settings(tmp_path / "progress.log"),
        )
        권한 = 합친것["permissions"]
        assert 권한["defaultMode"] == "dontAsk"
        assert {"Bash", "Edit", "Write", "NotebookEdit"} <= set(권한["deny"])
        assert "Read(~/.ssh/**)" in 권한["deny"]
        assert len(합친것["hooks"]["PreToolUse"]) == 1

    def test_소유자_요청에는_도구_차단이_없어_도구가_열린다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        # owner 덧씌움은 이제 실제 파일이다 — 자격증명류만 더 막고 Bash 는 안 막는다.
        덧씌움 = load_settings_file(상태 / "engine" / 소유자)
        합친것 = merge_settings(load_settings_file(상태 / "engine" / 공통), 덧씌움)
        assert "Bash" not in 합친것["permissions"]["deny"]
        assert any("token" in 항목 for 항목 in 합친것["permissions"]["deny"])

    def test_깨진_운영물은_조용히_넘어가지_않는다(self, tmp_path: Path) -> None:
        깨진것 = tmp_path / "settings-claude.json"
        깨진것.write_text('{"permissions": {"deny": {}}}', encoding="utf-8")
        with pytest.raises(ConfigError):
            load_settings_file(깨진것)


class Test까다로운_경로:
    """Placeholders must be substituted per value; splicing into raw text breaks JSON on
    quotes, backslashes and newlines.
    """

    @pytest.mark.parametrize(
        "이름",
        [
            '.shi"nji',
            ".shi\\nji",
            ".shi\nnji",
            ".shi nji",
        ],
    )
    def test_깨지는_글자가_들어도_설치된다(self, tmp_path: Path, 이름: str) -> None:
        상태 = tmp_path / 이름
        install_settings.install(상태, home=tmp_path)
        deny = load_settings_file(상태 / "engine" / 공통)["permissions"]["deny"]
        assert f"Read(~/{이름}/credentials.json)" in deny

    def test_상대_경로는_절대_경로로_기록된다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        install_settings.install(Path(".shinji"), home=tmp_path)
        deny = load_settings_file(tmp_path / ".shinji" / "engine" / 공통)["permissions"]["deny"]
        assert "Read(~/.shinji/credentials.json)" in deny


class Test어긋남점검:
    """install() skips existing files, so fixing the template never reaches a running bot;
    check() must report that drift."""

    def test_막_깐_상태는_어긋남이_없다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        assert install_settings.check(상태, home=tmp_path) == []

    def test_없는_덧씌움_파일을_보고한다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        (상태 / "engine" / 신뢰).unlink()
        결과 = install_settings.check(상태, home=tmp_path)
        assert len(결과) == 1 and 신뢰 in 결과[0] and "파일 없음" in 결과[0]

    def test_본보기에서_뺀_항목이_남으면_보고한다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        공통본 = 상태 / "engine" / 공통
        문서 = json.loads(공통본.read_text(encoding="utf-8"))
        문서["permissions"]["deny"].append("Read(~/.claude/**)")
        공통본.write_text(json.dumps(문서), encoding="utf-8")
        결과 = install_settings.check(상태, home=tmp_path)
        assert any("본보기에서 뺀 항목이 남음 Read(~/.claude/**)" in 줄 for 줄 in 결과)

    def test_본보기_항목이_빠지면_보고한다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        일반본 = 상태 / "engine" / 일반
        일반본.write_text('{"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}}', encoding="utf-8")
        결과 = install_settings.check(상태, home=tmp_path)
        assert 결과 == [f"{일반본} : 본보기에 있는데 없음 Read(~/.claude/**)"]

    def test_상태경로가_든_뺀_항목도_보고한다(self, tmp_path: Path) -> None:
        """RETIRED 항목에 __STATE__ 가 들면 운영물 표기로 바꿔 대조해야 한다 —
        치환하지 않으면 운영물에 남은 `Read(~/.shinji/engine/**)` 를 못 본다."""
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        공통본 = 상태 / "engine" / 공통
        문서 = json.loads(공통본.read_text(encoding="utf-8"))
        문서["permissions"]["deny"].append("Read(~/.shinji/engine/**)")
        공통본.write_text(json.dumps(문서), encoding="utf-8")
        결과 = install_settings.check(상태, home=tmp_path)
        assert any("뺀 항목이 남음 Read(~/.shinji/engine/**)" in 줄 for 줄 in 결과)

    def test_조직이_더한_항목과_더_넓은_항목은_보고하지_않는다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        공통본 = 상태 / "engine" / 공통
        문서 = json.loads(공통본.read_text(encoding="utf-8"))
        deny = 문서["permissions"]["deny"]
        좁은항목 = [항목 for 항목 in deny if 항목.startswith("Read(~/.config/")]
        문서["permissions"]["deny"] = [항목 for 항목 in deny if 항목 not in 좁은항목]
        문서["permissions"]["deny"] += ["Read(~/.config/**)", "Read(//srv/company/**)"]
        공통본.write_text(json.dumps(문서), encoding="utf-8")
        assert install_settings.check(상태, home=tmp_path) == []


class Test엔진디렉터리_읽기:
    """봇이 자기 엔진 settings·hooks 를 읽어 확인할 수 있어야 한다. 비밀값은
    이름에 env 가 든 파일과 gemini-home 에 있고, 그 둘만 막는다."""

    def test_본보기는_엔진_읽기를_통째로_막지_않는다(self) -> None:
        deny = load_settings_file(_ASSET_DIR / 공통)["permissions"]["deny"]
        assert "Read(__STATE__/engine/**)" not in deny
        assert "Read(__STATE__/engine/*env*)" in deny
        assert "Read(__STATE__/engine/gemini-home/**)" in deny

    def test_엔진_쓰기는_그대로_막는다(self) -> None:
        deny = load_settings_file(_ASSET_DIR / 공통)["permissions"]["deny"]
        assert "Write(__STATE__/engine/**)" in deny
        assert "Edit(__STATE__/engine/**)" in deny


class Test운영물맞춤:
    """install() 이 기존 파일을 건너뛰므로 본보기 수정이 도는 봇에 닿지 않는다.
    sync() 가 그 간격을 메운다."""

    def _옛운영물(self, tmp_path: Path) -> tuple[Path, Path]:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        공통본 = 상태 / "engine" / 공통
        문서 = json.loads(공통본.read_text(encoding="utf-8"))
        deny = [항목 for 항목 in 문서["permissions"]["deny"] if "engine/*env*" not in 항목]
        deny = [항목 for 항목 in deny if "engine/gemini-home" not in 항목]
        문서["permissions"]["deny"] = ["Read(~/.shinji/engine/**)", *deny]
        공통본.write_text(json.dumps(문서, ensure_ascii=False), encoding="utf-8")
        return 상태, 공통본

    def test_뺀_항목을_지우고_빠진_항목을_더한다(self, tmp_path: Path) -> None:
        상태, 공통본 = self._옛운영물(tmp_path)
        고친것 = install_settings.sync(상태, home=tmp_path)
        deny = load_settings_file(공통본)["permissions"]["deny"]
        assert "Read(~/.shinji/engine/**)" not in deny
        assert "Read(~/.shinji/engine/*env*)" in deny
        assert "Read(~/.shinji/engine/gemini-home/**)" in deny
        assert "Write(~/.shinji/engine/**)" in deny
        assert any("뺐다" in 줄 for 줄 in 고친것) and any("더했다" in 줄 for 줄 in 고친것)
        assert install_settings.check(상태, home=tmp_path) == []

    def test_고치기_전_파일을_남긴다(self, tmp_path: Path) -> None:
        상태, 공통본 = self._옛운영물(tmp_path)
        install_settings.sync(상태, home=tmp_path)
        백업 = 공통본.with_name(공통본.name + ".bak-sync")
        assert "Read(~/.shinji/engine/**)" in json.loads(백업.read_text(encoding="utf-8"))["permissions"]["deny"]

    def test_맞은_운영물은_건드리지_않는다(self, tmp_path: Path) -> None:
        상태 = tmp_path / ".shinji"
        install_settings.install(상태, home=tmp_path)
        before = (상태 / "engine" / 공통).read_text(encoding="utf-8")
        assert install_settings.sync(상태, home=tmp_path) == []
        assert (상태 / "engine" / 공통).read_text(encoding="utf-8") == before
        assert not (상태 / "engine" / (공통 + ".bak-sync")).exists()

    def test_조직이_더한_항목은_남긴다(self, tmp_path: Path) -> None:
        상태, 공통본 = self._옛운영물(tmp_path)
        문서 = json.loads(공통본.read_text(encoding="utf-8"))
        문서["permissions"]["deny"].append("Read(//srv/company/**)")
        공통본.write_text(json.dumps(문서, ensure_ascii=False), encoding="utf-8")
        install_settings.sync(상태, home=tmp_path)
        assert "Read(//srv/company/**)" in load_settings_file(공통본)["permissions"]["deny"]
