"""Slack app manifest contract.

Checks the canonical manifests in the repo; drift against live apps needs the network and is covered by `slack-app.py
diff`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.slack.manifest import AppManifest, ManifestContract, ManifestDiff

REPO = Path(__file__).resolve().parents[2]
SLACK_APPS = REPO / "slack-apps"


def _정책_어긋남(기준: AppManifest, 정본: AppManifest) -> list[str]:
    어긋남 = []
    if sorted(정본.bot_events) != sorted(기준.bot_events):
        어긋남.append(f"이벤트 {sorted(정본.bot_events)} != {sorted(기준.bot_events)}")
    if dict(정본.app_home) != dict(기준.app_home):
        어긋남.append(f"앱 홈 {dict(정본.app_home)} != {dict(기준.app_home)}")
    빠진 = sorted(set(기준.bot_scopes) - set(정본.bot_scopes))
    if 빠진:
        어긋남.append(f"빠진 스코프 {빠진}")
    return 어긋남


def _정본_경로들() -> list[Path]:
    """Names starting with an underscore are templates, not bots."""
    return sorted(p for p in SLACK_APPS.glob("*.json") if not p.name.startswith("_"))


def _온전한_매니페스트() -> dict[str, Any]:
    return {
        "display_information": {"name": "예시봇"},
        "features": {
            "bot_user": {"display_name": "example", "always_online": True},
            "app_home": {
                "home_tab_enabled": False,
                "messages_tab_enabled": True,
                "messages_tab_read_only_enabled": False,
            },
        },
        "oauth_config": {"scopes": {"bot": ["im:history", "im:read", "im:write", "chat:write"]}},
        "settings": {"event_subscriptions": {"bot_events": ["app_mention", "message.im"]}},
    }


class TestManifestContract:
    def test_온전한_매니페스트는_위반이_없다(self) -> None:
        assert ManifestContract().violations(AppManifest(_온전한_매니페스트())) == []

    def test_app_home_이_통째로_없으면_잡는다(self) -> None:
        """Slack treats a missing app_home as the Messages tab being off, so the DM input cannot be opened."""
        data = _온전한_매니페스트()
        del data["features"]["app_home"]
        위반 = ManifestContract().violations(AppManifest(data))
        assert any("messages_tab_enabled" in v for v in 위반)

    def test_메시지탭이_꺼져_있으면_잡는다(self) -> None:
        data = _온전한_매니페스트()
        data["features"]["app_home"]["messages_tab_enabled"] = False
        assert any("messages_tab_enabled" in v for v in ManifestContract().violations(AppManifest(data)))

    def test_메시지탭이_읽기전용이면_잡는다(self) -> None:
        data = _온전한_매니페스트()
        data["features"]["app_home"]["messages_tab_read_only_enabled"] = True
        assert any("read_only" in v for v in ManifestContract().violations(AppManifest(data)))

    def test_message_im_이벤트가_없으면_잡는다(self) -> None:
        data = _온전한_매니페스트()
        data["settings"]["event_subscriptions"]["bot_events"] = ["app_mention"]
        assert any("message.im" in v for v in ManifestContract().violations(AppManifest(data)))

    @pytest.mark.parametrize("scope", ["im:history", "im:read", "im:write", "chat:write"])
    def test_DM_왕복에_필요한_스코프가_없으면_잡는다(self, scope: str) -> None:
        """Checks chat:write too: if it vanished from all manifests and the template together,
        the policy fingerprint and the contract would still pass."""
        data = _온전한_매니페스트()
        data["oauth_config"]["scopes"]["bot"].remove(scope)
        assert any(scope in v for v in ManifestContract().violations(AppManifest(data)))

    def test_username_이_ASCII_가_아니면_잡는다(self) -> None:
        """apps.manifest.export returns a non-ASCII username but apps.manifest.update rejects it with bad_username."""
        data = _온전한_매니페스트()
        data["features"]["bot_user"]["display_name"] = "아스카"
        assert any("display_name" in v for v in ManifestContract().violations(AppManifest(data)))

    def test_위반을_한꺼번에_전부_낸다(self) -> None:
        위반 = ManifestContract().violations(AppManifest({}))
        assert len(위반) >= 5


class TestAppManifest:
    def test_정책_지문이_같은_정책이면_같다(self) -> None:
        한쪽 = AppManifest(_온전한_매니페스트())
        다른쪽_자료 = _온전한_매니페스트()
        다른쪽_자료["display_information"]["name"] = "다른봇"
        다른쪽_자료["features"]["bot_user"]["display_name"] = "other"
        assert 한쪽.policy_fingerprint() == AppManifest(다른쪽_자료).policy_fingerprint()

    def test_정책_지문이_스코프_차이를_잡는다(self) -> None:
        자료 = _온전한_매니페스트()
        자료["oauth_config"]["scopes"]["bot"].append("files:read")
        assert AppManifest(_온전한_매니페스트()).policy_fingerprint() != AppManifest(자료).policy_fingerprint()

    def test_정책_지문이_순서에_흔들리지_않는다(self) -> None:
        자료 = _온전한_매니페스트()
        자료["oauth_config"]["scopes"]["bot"].reverse()
        자료["settings"]["event_subscriptions"]["bot_events"].reverse()
        assert AppManifest(_온전한_매니페스트()).policy_fingerprint() == AppManifest(자료).policy_fingerprint()

    def test_정책_지문이_app_home_차이를_잡는다(self) -> None:
        """If the fingerprint ignored this field, "same policy" would pass even with DM off on one bot."""
        자료 = _온전한_매니페스트()
        자료["features"]["app_home"]["messages_tab_enabled"] = False
        assert AppManifest(_온전한_매니페스트()).policy_fingerprint() != AppManifest(자료).policy_fingerprint()

    def test_정책_지문이_app_home_누락을_잡는다(self) -> None:
        자료 = _온전한_매니페스트()
        del 자료["features"]["app_home"]
        assert AppManifest(_온전한_매니페스트()).policy_fingerprint() != AppManifest(자료).policy_fingerprint()

    def test_정책_지문이_이벤트_차이를_잡는다(self) -> None:
        자료 = _온전한_매니페스트()
        자료["settings"]["event_subscriptions"]["bot_events"].append("reaction_added")
        assert AppManifest(_온전한_매니페스트()).policy_fingerprint() != AppManifest(자료).policy_fingerprint()


class Test저장소정본:
    def test_정책_원천인_템플릿이_있다(self) -> None:
        """Manifests are org-specific and untracked (docs/packaging-boundary.md), so a fresh clone has none;
        the template still carries the policy and must not disappear."""
        assert (SLACK_APPS / "_template.json").is_file()

    def test_정본이_전부_계약을_지킨다(self) -> None:
        나쁨 = {
            p.name: ManifestContract().violations(AppManifest.from_path(p))
            for p in [*_정본_경로들(), SLACK_APPS / "_template.json"]
        }
        assert {k: v for k, v in 나쁨.items() if v} == {}

    def test_정본마다_템플릿_정책을_빠짐없이_갖는다(self) -> None:
        """The template is the minimum policy: events and app home must match, scopes must include all
        template scopes. A bot may have more scopes (the aoi app gets more in another workspace)."""
        기준 = AppManifest.from_path(SLACK_APPS / "_template.json")
        어긋남 = {
            p.name: _정책_어긋남(기준, AppManifest.from_path(p)) for p in _정본_경로들()
        }
        assert {k: v for k, v in 어긋남.items() if v} == {}

    def test_스코프가_빠진_정본은_걸린다(self) -> None:
        기준 = AppManifest(_온전한_매니페스트())
        자료 = _온전한_매니페스트()
        자료["oauth_config"]["scopes"]["bot"] = 자료["oauth_config"]["scopes"]["bot"][1:]
        assert _정책_어긋남(기준, AppManifest(자료))

    def test_스코프를_더_가진_정본은_통과한다(self) -> None:
        기준 = AppManifest(_온전한_매니페스트())
        자료 = _온전한_매니페스트()
        자료["oauth_config"]["scopes"]["bot"].append("canvases:write")
        assert _정책_어긋남(기준, AppManifest(자료)) == []

    def test_이벤트가_다른_정본은_걸린다(self) -> None:
        기준 = AppManifest(_온전한_매니페스트())
        자료 = _온전한_매니페스트()
        자료["settings"]["event_subscriptions"]["bot_events"].append("reaction_added")
        assert _정책_어긋남(기준, AppManifest(자료))

    def test_프로필마다_정본이_있다(self) -> None:
        프로필 = {
            p.stem for p in (REPO / "profiles").glob("*.json") if not p.name.endswith(".example.json")
        }
        정본 = {p.stem for p in _정본_경로들()}
        assert 프로필 <= 정본, f"정본이 없는 프로필: {프로필 - 정본}"

    def test_정본_파일이_읽히는_JSON_이다(self) -> None:
        for p in [*_정본_경로들(), SLACK_APPS / "_template.json"]:
            assert isinstance(json.loads(p.read_text(encoding="utf-8")), dict), p


class Test템플릿렌더링:
    def test_이름_두_자리를_각각_채운다(self, tmp_path: Path) -> None:
        template = tmp_path / "t.json"
        template.write_text(
            json.dumps({
                "display_information": {"name": "__DISPLAY__", "description": "__DISPLAY__ 에이전트"},
                "features": {"bot_user": {"display_name": "__NAME__"}},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        m = AppManifest.from_template(template, name="rei", display="아야나미 레이")
        assert m.raw["display_information"]["name"] == "아야나미 레이"
        assert m.raw["display_information"]["description"] == "아야나미 레이 에이전트"
        # Display name and Slack internal username are different fields; putting one value in
        # both makes apps.manifest.update reject with bad_username.
        assert m.bot_username == "rei"

    def test_채우지_못한_자리를_남기지_않는다(self, tmp_path: Path) -> None:
        template = tmp_path / "t.json"
        template.write_text(json.dumps({"features": {"bot_user": {"display_name": "__MISSING__"}}}), encoding="utf-8")
        with pytest.raises(ValueError, match="__MISSING__"):
            AppManifest.from_template(template, name="rei", display="레이")

    def test_저장소_템플릿으로_만든_것이_계약을_지킨다(self) -> None:
        """Checking only the template file is not enough: substitution can corrupt contract fields."""
        m = AppManifest.from_template(SLACK_APPS / "_template.json", name="newbot", display="새봇")
        assert ManifestContract().violations(m) == []

    def test_저장소_템플릿으로_만든_것이_기존_봇과_같은_정책이다(self) -> None:
        정본들 = _정본_경로들()
        if not 정본들:
            pytest.skip("정본은 .gitignore 대상이라 clone 한 저장소에는 없다")
        m = AppManifest.from_template(SLACK_APPS / "_template.json", name="newbot", display="새봇")
        어긋남 = {p.name: _정책_어긋남(m, AppManifest.from_path(p)) for p in 정본들}
        assert {k: v for k, v in 어긋남.items() if v} == {}


class Test생성스크립트연결:
    """A correct render function is not enough: if new-bot.sh does not call it, new bots still differ."""

    def test_new_bot_이_템플릿_렌더링을_부른다(self) -> None:
        본문 = (REPO / "tools" / "new-bot.sh").read_text(encoding="utf-8")
        assert "from_template" in 본문
        assert "slack-apps/_template.json" in 본문


class TestManifestDiff:
    """Compare the repo manifests with the settings actually live on Slack.

    Contract tests only see the intended settings; a manifest fix that was never applied still passes."""

    def test_같으면_차이가_없다(self) -> None:
        assert ManifestDiff().differences(
            AppManifest(_온전한_매니페스트()), AppManifest(_온전한_매니페스트())
        ) == []

    def test_슬랙이_채우는_필드는_차이가_아니다(self) -> None:
        """Slack fills fields we never wrote; only allowlisted paths are ignored as differences."""
        원격 = _온전한_매니페스트()
        원격["settings"]["org_deploy_enabled"] = False
        원격["display_information"]["long_description"] = "슬랙이 붙인 것"
        assert ManifestDiff().differences(AppManifest(_온전한_매니페스트()), AppManifest(원격)) == []

    def test_허용_목록_밖의_원격_추가는_잡는다(self) -> None:
        """A feature a human enabled in the Slack UI shows up in this form; ignoring it along with
        generated entries would leave no trace of who enabled what."""
        원격 = _온전한_매니페스트()
        원격["settings"]["socket_mode_enabled"] = True
        원격["features"]["shortcuts"] = [{"name": "사람이 켠 것"}]
        차이 = ManifestDiff().differences(AppManifest(_온전한_매니페스트()), AppManifest(원격))
        assert len(차이) == 2, 차이
        assert any("settings.socket_mode_enabled" in d for d in 차이)
        assert any("features.shortcuts" in d for d in 차이)
        assert all("정본에 없다" in d for d in 차이), 차이

    def test_묶음째_새로_생겨도_안이_전부_허용이면_차이가_아니다(self) -> None:
        """Some manifests omit settings entirely, so Slack-filled org_deploy_enabled looks like a new key
        as a whole group; a group holding only allowed paths is not a diff."""
        정본 = _온전한_매니페스트()
        del 정본["settings"]
        원격 = _온전한_매니페스트()
        원격["settings"] = {"org_deploy_enabled": False}
        assert ManifestDiff().differences(AppManifest(정본), AppManifest(원격)) == []

    def test_새_묶음_안의_허용_밖_항목은_잡는다(self) -> None:
        정본 = _온전한_매니페스트()
        del 정본["settings"]
        원격 = _온전한_매니페스트()
        원격["settings"] = {"org_deploy_enabled": False, "socket_mode_enabled": True}
        [차이] = ManifestDiff().differences(AppManifest(정본), AppManifest(원격))
        assert "settings.socket_mode_enabled" in 차이

    def test_중첩된_원격_추가도_경로로_잡는다(self) -> None:
        원격 = _온전한_매니페스트()
        원격["features"]["app_home"]["새로_생긴_설정"] = True
        [차이] = ManifestDiff().differences(AppManifest(_온전한_매니페스트()), AppManifest(원격))
        assert "features.app_home.새로_생긴_설정" in 차이

    def test_허용_목록이_실측에_근거한다(self) -> None:
        assert set(ManifestDiff.SLACK_FILLED_PATHS) == {
            "settings.org_deploy_enabled",
            "display_information.long_description",
        }

    def test_값이_다르면_경로와_함께_잡는다(self) -> None:
        원격 = _온전한_매니페스트()
        원격["features"]["app_home"]["messages_tab_enabled"] = False
        차이 = ManifestDiff().differences(AppManifest(_온전한_매니페스트()), AppManifest(원격))
        assert len(차이) == 1
        assert "features.app_home.messages_tab_enabled" in 차이[0]

    def test_정본에_있는_키가_원격에_없으면_잡는다(self) -> None:
        원격 = _온전한_매니페스트()
        del 원격["features"]["app_home"]
        차이 = ManifestDiff().differences(AppManifest(_온전한_매니페스트()), AppManifest(원격))
        assert any("features.app_home" in d and "없다" in d for d in 차이)

    def test_문자열_목록의_순서는_차이가_아니다(self) -> None:
        원격 = _온전한_매니페스트()
        원격["oauth_config"]["scopes"]["bot"].reverse()
        assert ManifestDiff().differences(AppManifest(_온전한_매니페스트()), AppManifest(원격)) == []

    def test_문자열_목록의_원소_차이는_잡는다(self) -> None:
        원격 = _온전한_매니페스트()
        원격["settings"]["event_subscriptions"]["bot_events"].append("assistant_thread_started")
        차이 = ManifestDiff().differences(AppManifest(_온전한_매니페스트()), AppManifest(원격))
        assert any("bot_events" in d for d in 차이)

    def test_차이를_한꺼번에_전부_낸다(self) -> None:
        원격 = _온전한_매니페스트()
        del 원격["features"]["app_home"]
        원격["features"]["bot_user"]["display_name"] = "다름"
        원격["oauth_config"]["scopes"]["bot"] = []
        assert len(ManifestDiff().differences(AppManifest(_온전한_매니페스트()), AppManifest(원격))) >= 3
