"""Reading the Claude account file on every turn to pick the token.

Switching accounts must take effect on the next turn by editing one file, without a restart.
"""

from __future__ import annotations

from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy


def _policy():
    return ClaudeEnvironmentPolicy(profile_name="examplebot", home_dir=None)


def _source(tmp_path, account):
    tokens = tmp_path / "tokens"
    tokens.mkdir(exist_ok=True)
    (tokens / "bot").write_text("tok-bot\n")
    (tokens / "personal").write_text("tok-personal\n")
    acct = tmp_path / "claude_account"
    acct.write_text(account + "\n")
    return {
        "PATH": "/usr/bin", "HOME": str(tmp_path),
        "CLAUDE_CODE_OAUTH_TOKEN": "tok-launch",
        "CLAUDE_ACCOUNT_FILE": str(acct),
        "CLAUDE_TOKEN_DIRS": str(tmp_path / "missing") + ":" + str(tokens),
    }


def test_uses_token_in_account_file(tmp_path):
    env = _policy().build(_source(tmp_path, "personal"))
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-personal"


def test_changing_account_file_is_reflected_in_next_build(tmp_path):
    src = _source(tmp_path, "personal")
    policy = _policy()
    assert policy.build(src)["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-personal"
    (tmp_path / "claude_account").write_text("bot")
    assert policy.build(src)["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-bot"


def test_account_without_token_keeps_startup_token(tmp_path):
    env = _policy().build(_source(tmp_path, "nobody"))
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-launch"


def test_ignores_account_name_containing_path_characters(tmp_path):
    env = _policy().build(_source(tmp_path, "../tokens/bot"))
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-launch"


def test_existing_behavior_without_config(tmp_path):
    src = {"PATH": "/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "tok-launch"}
    assert _policy().build(src)["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-launch"


def test_account_variable_is_not_passed_to_child_environment(tmp_path):
    env = _policy().build(_source(tmp_path, "bot"))
    assert "CLAUDE_ACCOUNT_FILE" not in env and "CLAUDE_TOKEN_DIRS" not in env


def test_passes_account_name_chosen_this_turn_to_child_environment(tmp_path):
    """Claude Code strips the token variable for child shells, so the account name is passed for the wrapper to re-pick
    it.
    """
    src = _source(tmp_path, "personal")
    policy = _policy()
    assert policy.build(src)["CLAUDE_ACCOUNT"] == "personal"
    (tmp_path / "claude_account").write_text("bot")
    assert policy.build(src)["CLAUDE_ACCOUNT"] == "bot"


def test_account_name_whose_token_was_not_found_is_not_passed(tmp_path):
    env = _policy().build(_source(tmp_path, "nobody"))
    assert "CLAUDE_ACCOUNT" not in env


def test_no_account_file_means_no_account_name_either(tmp_path):
    src = {"PATH": "/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "tok-launch", "CLAUDE_ACCOUNT": "stale"}
    assert "CLAUDE_ACCOUNT" not in _policy().build(src)
