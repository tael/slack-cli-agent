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


def _policy_mismatch(baseline: AppManifest, canonical: AppManifest) -> list[str]:
    mismatch = []
    if sorted(canonical.bot_events) != sorted(baseline.bot_events):
        mismatch.append(f"이벤트 {sorted(canonical.bot_events)} != {sorted(baseline.bot_events)}")
    if dict(canonical.app_home) != dict(baseline.app_home):
        mismatch.append(f"앱 홈 {dict(canonical.app_home)} != {dict(baseline.app_home)}")
    missing = sorted(set(baseline.bot_scopes) - set(canonical.bot_scopes))
    if missing:
        mismatch.append(f"빠진 스코프 {missing}")
    return mismatch


def _canonical_paths() -> list[Path]:
    """Names starting with an underscore are templates, not bots."""
    return sorted(p for p in SLACK_APPS.glob("*.json") if not p.name.startswith("_"))


def _intact_manifest() -> dict[str, Any]:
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
    def test_intact_manifest_has_no_violation(self) -> None:
        assert ManifestContract().violations(AppManifest(_intact_manifest())) == []

    def test_catches_app_home_missing_entirely(self) -> None:
        """Slack treats a missing app_home as the Messages tab being off, so the DM input cannot be opened."""
        data = _intact_manifest()
        del data["features"]["app_home"]
        violation = ManifestContract().violations(AppManifest(data))
        assert any("messages_tab_enabled" in v for v in violation)

    def test_it_catches_the_messages_tab_being_off(self) -> None:
        data = _intact_manifest()
        data["features"]["app_home"]["messages_tab_enabled"] = False
        assert any("messages_tab_enabled" in v for v in ManifestContract().violations(AppManifest(data)))

    def test_it_catches_the_messages_tab_being_read_only(self) -> None:
        data = _intact_manifest()
        data["features"]["app_home"]["messages_tab_read_only_enabled"] = True
        assert any("read_only" in v for v in ManifestContract().violations(AppManifest(data)))

    def test_missing_message_im_event_is_caught(self) -> None:
        data = _intact_manifest()
        data["settings"]["event_subscriptions"]["bot_events"] = ["app_mention"]
        assert any("message.im" in v for v in ManifestContract().violations(AppManifest(data)))

    @pytest.mark.parametrize("scope", ["im:history", "im:read", "im:write", "chat:write"])
    def test_catches_missing_scope_needed_for_dm_round_trip(self, scope: str) -> None:
        """Checks chat:write too: if it vanished from all manifests and the template together,
        the policy fingerprint and the contract would still pass."""
        data = _intact_manifest()
        data["oauth_config"]["scopes"]["bot"].remove(scope)
        assert any(scope in v for v in ManifestContract().violations(AppManifest(data)))

    def test_non_ascii_username_is_caught(self) -> None:
        """apps.manifest.export returns a non-ASCII username but apps.manifest.update rejects it with bad_username."""
        data = _intact_manifest()
        data["features"]["bot_user"]["display_name"] = "아스카"
        assert any("display_name" in v for v in ManifestContract().violations(AppManifest(data)))

    def test_emits_all_violations_at_once(self) -> None:
        violation = ManifestContract().violations(AppManifest({}))
        assert len(violation) >= 5


class TestAppManifest:
    def test_the_policy_fingerprint_is_equal_for_the_same_policy(self) -> None:
        one_side = AppManifest(_intact_manifest())
        other_side_data = _intact_manifest()
        other_side_data["display_information"]["name"] = "다른봇"
        other_side_data["features"]["bot_user"]["display_name"] = "other"
        assert one_side.policy_fingerprint() == AppManifest(other_side_data).policy_fingerprint()

    def test_the_policy_fingerprint_catches_a_scope_difference(self) -> None:
        material = _intact_manifest()
        material["oauth_config"]["scopes"]["bot"].append("files:read")
        assert AppManifest(_intact_manifest()).policy_fingerprint() != AppManifest(material).policy_fingerprint()

    def test_the_policy_fingerprint_is_not_shaken_by_order(self) -> None:
        material = _intact_manifest()
        material["oauth_config"]["scopes"]["bot"].reverse()
        material["settings"]["event_subscriptions"]["bot_events"].reverse()
        assert AppManifest(_intact_manifest()).policy_fingerprint() == AppManifest(material).policy_fingerprint()

    def test_the_policy_fingerprint_catches_an_app_home_difference(self) -> None:
        """If the fingerprint ignored this field, "same policy" would pass even with DM off on one bot."""
        material = _intact_manifest()
        material["features"]["app_home"]["messages_tab_enabled"] = False
        assert AppManifest(_intact_manifest()).policy_fingerprint() != AppManifest(material).policy_fingerprint()

    def test_the_policy_fingerprint_catches_an_app_home_omission(self) -> None:
        material = _intact_manifest()
        del material["features"]["app_home"]
        assert AppManifest(_intact_manifest()).policy_fingerprint() != AppManifest(material).policy_fingerprint()

    def test_the_policy_fingerprint_catches_an_event_difference(self) -> None:
        material = _intact_manifest()
        material["settings"]["event_subscriptions"]["bot_events"].append("reaction_added")
        assert AppManifest(_intact_manifest()).policy_fingerprint() != AppManifest(material).policy_fingerprint()


class TestRepositoryCanonicalCopy:
    def test_the_template_that_is_the_policy_source_exists(self) -> None:
        """Manifests are org-specific and untracked (docs/packaging-boundary.md), so a fresh clone has none;
        the template still carries the policy and must not disappear."""
        assert (SLACK_APPS / "_template.json").is_file()

    def test_the_template_subscribes_to_the_agent_stop_event_without_requiring_it(self) -> None:
        template = AppManifest.from_path(SLACK_APPS / "_template.json")

        assert "agent_session_stopped" in template.bot_events
        assert "agent_session_stopped" not in ManifestContract.REQUIRED_EVENTS

    def test_all_canonicals_honor_the_contract(self) -> None:
        bad = {
            p.name: ManifestContract().violations(AppManifest.from_path(p))
            for p in [*_canonical_paths(), SLACK_APPS / "_template.json"]
        }
        assert {k: v for k, v in bad.items() if v} == {}

    def test_every_canonical_has_the_template_policy_without_omission(self) -> None:
        """The template is the minimum policy: events and app home must match, scopes must include all
        template scopes. A bot may have more scopes (the aoi app gets more in another workspace)."""
        baseline = AppManifest.from_path(SLACK_APPS / "_template.json")
        mismatch = {
            p.name: _policy_mismatch(baseline, AppManifest.from_path(p)) for p in _canonical_paths()
        }
        assert {k: v for k, v in mismatch.items() if v} == {}

    def test_canonical_missing_scope_is_caught(self) -> None:
        baseline = AppManifest(_intact_manifest())
        material = _intact_manifest()
        material["oauth_config"]["scopes"]["bot"] = material["oauth_config"]["scopes"]["bot"][1:]
        assert _policy_mismatch(baseline, AppManifest(material))

    def test_canonical_with_extra_scope_passes(self) -> None:
        baseline = AppManifest(_intact_manifest())
        material = _intact_manifest()
        material["oauth_config"]["scopes"]["bot"].append("canvases:write")
        assert _policy_mismatch(baseline, AppManifest(material)) == []

    def test_canonical_with_different_event_is_caught(self) -> None:
        baseline = AppManifest(_intact_manifest())
        material = _intact_manifest()
        material["settings"]["event_subscriptions"]["bot_events"].append("reaction_added")
        assert _policy_mismatch(baseline, AppManifest(material))

    def test_each_profile_has_a_canonical_copy(self) -> None:
        profile = {
            p.stem for p in (REPO / "profiles").glob("*.json") if not p.name.endswith(".example.json")
        }
        canonical = {p.stem for p in _canonical_paths()}
        assert profile <= canonical, f"정본이 없는 프로필: {profile - canonical}"

    def test_the_canonical_file_is_readable_json(self) -> None:
        for p in [*_canonical_paths(), SLACK_APPS / "_template.json"]:
            assert isinstance(json.loads(p.read_text(encoding="utf-8")), dict), p


class TestTemplateRendering:
    def test_fills_two_name_slots_each(self, tmp_path: Path) -> None:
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

    def test_leaves_no_slot_unfilled(self, tmp_path: Path) -> None:
        template = tmp_path / "t.json"
        template.write_text(json.dumps({"features": {"bot_user": {"display_name": "__MISSING__"}}}), encoding="utf-8")
        with pytest.raises(ValueError, match="__MISSING__"):
            AppManifest.from_template(template, name="rei", display="레이")

    def test_one_built_from_the_repository_template_honors_the_contract(self) -> None:
        """Checking only the template file is not enough: substitution can corrupt contract fields."""
        m = AppManifest.from_template(SLACK_APPS / "_template.json", name="newbot", display="새봇")
        assert ManifestContract().violations(m) == []

    def test_one_built_from_the_repository_template_has_the_same_policy_as_existing_bots(self) -> None:
        canonicals = _canonical_paths()
        if not canonicals:
            pytest.skip("정본은 .gitignore 대상이라 clone 한 저장소에는 없다")
        m = AppManifest.from_template(SLACK_APPS / "_template.json", name="newbot", display="새봇")
        mismatch = {p.name: _policy_mismatch(m, AppManifest.from_path(p)) for p in canonicals}
        assert {k: v for k, v in mismatch.items() if v} == {}


class TestGenerationScriptConnection:
    """A correct render function is not enough: if new-bot.sh does not call it, new bots still differ."""

    def test_new_bot_calls_template_rendering(self) -> None:
        body = (REPO / "tools" / "new-bot.sh").read_text(encoding="utf-8")
        assert "from_template" in body
        assert "slack-apps/_template.json" in body


class TestManifestDiff:
    """Compare the repo manifests with the settings actually live on Slack.

    Contract tests only see the intended settings; a manifest fix that was never applied still passes."""

    def test_equal_means_no_difference(self) -> None:
        assert ManifestDiff().differences(
            AppManifest(_intact_manifest()), AppManifest(_intact_manifest())
        ) == []

    def test_fields_slack_fills_are_not_a_difference(self) -> None:
        """Slack fills fields we never wrote; only allowlisted paths are ignored as differences."""
        remote = _intact_manifest()
        remote["settings"]["org_deploy_enabled"] = False
        remote["display_information"]["long_description"] = "슬랙이 붙인 것"
        assert ManifestDiff().differences(AppManifest(_intact_manifest()), AppManifest(remote)) == []

    def test_catches_a_remote_addition_outside_the_allowed_list(self) -> None:
        """A feature a human enabled in the Slack UI shows up in this form; ignoring it along with
        generated entries would leave no trace of who enabled what."""
        remote = _intact_manifest()
        remote["settings"]["socket_mode_enabled"] = True
        remote["features"]["shortcuts"] = [{"name": "사람이 켠 것"}]
        difference = ManifestDiff().differences(AppManifest(_intact_manifest()), AppManifest(remote))
        assert len(difference) == 2, difference
        assert any("settings.socket_mode_enabled" in d for d in difference)
        assert any("features.shortcuts" in d for d in difference)
        assert all("정본에 없다" in d for d in difference), difference

    def test_even_if_a_whole_bundle_is_newly_created_it_is_not_a_difference_when_all_inside_is_allowed(self) -> None:
        """Some manifests omit settings entirely, so Slack-filled org_deploy_enabled looks like a new key
        as a whole group; a group holding only allowed paths is not a diff."""
        canonical = _intact_manifest()
        del canonical["settings"]
        remote = _intact_manifest()
        remote["settings"] = {"org_deploy_enabled": False}
        assert ManifestDiff().differences(AppManifest(canonical), AppManifest(remote)) == []

    def test_catches_off_allowance_item_inside_new_bundle(self) -> None:
        canonical = _intact_manifest()
        del canonical["settings"]
        remote = _intact_manifest()
        remote["settings"] = {"org_deploy_enabled": False, "socket_mode_enabled": True}
        [difference] = ManifestDiff().differences(AppManifest(canonical), AppManifest(remote))
        assert "settings.socket_mode_enabled" in difference

    def test_a_nested_remote_addition_is_also_caught_as_a_path(self) -> None:
        remote = _intact_manifest()
        remote["features"]["app_home"]["새로_생긴_설정"] = True
        [difference] = ManifestDiff().differences(AppManifest(_intact_manifest()), AppManifest(remote))
        assert "features.app_home.새로_생긴_설정" in difference

    def test_allowed_list_is_grounded_in_measurement(self) -> None:
        assert set(ManifestDiff.SLACK_FILLED_PATHS) == {
            "settings.org_deploy_enabled",
            "display_information.long_description",
        }

    def test_differing_values_are_caught_with_the_path(self) -> None:
        remote = _intact_manifest()
        remote["features"]["app_home"]["messages_tab_enabled"] = False
        difference = ManifestDiff().differences(AppManifest(_intact_manifest()), AppManifest(remote))
        assert len(difference) == 1
        assert "features.app_home.messages_tab_enabled" in difference[0]

    def test_a_key_in_the_canonical_missing_from_the_remote_is_caught(self) -> None:
        remote = _intact_manifest()
        del remote["features"]["app_home"]
        difference = ManifestDiff().differences(AppManifest(_intact_manifest()), AppManifest(remote))
        assert any("features.app_home" in d and "없다" in d for d in difference)

    def test_the_order_of_a_string_list_is_not_a_difference(self) -> None:
        remote = _intact_manifest()
        remote["oauth_config"]["scopes"]["bot"].reverse()
        assert ManifestDiff().differences(AppManifest(_intact_manifest()), AppManifest(remote)) == []

    def test_an_element_difference_in_a_string_list_is_caught(self) -> None:
        remote = _intact_manifest()
        remote["settings"]["event_subscriptions"]["bot_events"].append("assistant_thread_started")
        difference = ManifestDiff().differences(AppManifest(_intact_manifest()), AppManifest(remote))
        assert any("bot_events" in d for d in difference)

    def test_emits_all_differences_at_once(self) -> None:
        remote = _intact_manifest()
        del remote["features"]["app_home"]
        remote["features"]["bot_user"]["display_name"] = "다름"
        remote["oauth_config"]["scopes"]["bot"] = []
        assert len(ManifestDiff().differences(AppManifest(_intact_manifest()), AppManifest(remote))) >= 3
