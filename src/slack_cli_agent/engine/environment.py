"""Chooses which environment variables to pass to an engine process.

Every engine's environment is allowlist style: only a minimal
PATH/LANG/HOME plus BOT_PROFILE and the engine's own home path get
through, so a risky variable appearing in the parent process can't
silently leak in. Claude's OAuth token path is kept working by
explicitly allowing CLAUDE_CODE_OAUTH_TOKEN through.

Skipping the engine's own home path lets it fall through to the user's
personal config, session, and auth — breaking isolation, which is the
reason this module exists.

Reads only from the caller-supplied source_env, not os.environ
directly, so tests aren't coupled to the real process environment.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..core.errors import ConfigError

#: Fixed values that stop git and gh from waiting on a terminal. A bot
#: turn has no one at the keyboard: a credential prompt or a gh confirmation
#: holds the process until the turn timeout kills it. Not credentials, so
#: every engine gets them, and they overwrite whatever the parent had.
NON_INTERACTIVE_ENV: Mapping[str, str] = {
    "GIT_TERMINAL_PROMPT": "0",
    "GH_PROMPT_DISABLED": "1",
    "CI": "1",
}

#: Fixed on every claude turn. A headless turn ends at its result event, so a
#: background task (Agent's default async launch, Bash run_in_background)
#: comes back as a <task-notification> user row and a second result in the
#: same process; the guard hooks read that row as human input. With this set
#: the Agent call waits for its result and parallel calls in one response
#: still overlap.
CLAUDE_SYNC_TASKS_ENV: Mapping[str, str] = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}

#: ripgrep config that skips vendored dependency trees. A path, not a
#: credential; build() exports it on every engine unless already set.
RIPGREP_CONFIG_FILE = Path(__file__).resolve().parent.parent / "guard" / "ripgreprc"

#: curl reads $CURL_HOME/.curlrc. The bundled one caps connect and stalled
#: transfers at 10 seconds; an explicit --max-time on the command line still wins.
CURL_HOME_DIR = Path(__file__).resolve().parent / "curl"

#: Longest default Bash timeout in seconds. Bot turns cannot use
#: run_in_background (CLAUDE_SYNC_TASKS_ENV removes it from the tool schema), so a test
#: run or a download that takes over Claude Code's own 120 s default is killed and
#: redone unless the call names a longer timeout. The default stays well under the
#: turn's Bash ceiling: a default as long as the whole turn exceeds the time left on
#: every call after the first and makes the PreToolUse guard rewrite each one.
BASH_DEFAULT_TIMEOUT_CAP_SEC = 150

#: Seconds left at the end of a turn for writing the answer. Must equal
#: guard/pretool/turn_budget.DEFAULT_WRAPUP_SEC; a test pins the two together.
TURN_WRAPUP_SEC = 60

#: Network waits in ms when the parent sets none. The MCP servers the
#: installed profiles configure (arxiv, asta, github, slack_readonly) are web
#: API calls. A bot with a long-running MCP tool, such as snowflake queries,
#: sets MCP_TOOL_TIMEOUT in its own environment; the parent value wins.
#: WEBFETCH_DEADLINE caps a WebFetch end to end and WEBFETCH_SILENCE caps the
#: wait for data.
DEFAULT_MCP_TOOL_TIMEOUT_MS = "10000"
DEFAULT_WEBFETCH_DEADLINE_MS = "10000"
DEFAULT_WEBFETCH_SILENCE_MS = "10000"


def tcc_exempt_env(paths: Sequence[str]) -> dict[str, str]:
    """SCA_TCC_EXEMPT_PATHS for the guard hooks; {} when the profile lists none."""
    return {"SCA_TCC_EXEMPT_PATHS": os.pathsep.join(paths)} if paths else {}


#: Comma-separated extra names the turn ID is also exported under, read from
#: the bot process's own environment (the profile's run.sh). Helper scripts
#: written for another runtime read the turn key under their own name and
#: would otherwise log an empty turn. The list itself is not passed on.
TURN_ID_ALIASES_ENV = "SCA_TURN_ID_ALIASES"

_ALIAS_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")

#: Names an alias may never take even when the policy left them unset: the
#: fixed base env and engine homes (build() sets CODEX_HOME/HOME after
#: _base_env). Everything else the policy fills is protected by
#: _with_turn_id() reading the env it already built.
_RESERVED_ALIAS_NAMES = frozenset({
    "PATH", "LANG", "HOME", "USER", "SHELL", "BOT_PROFILE", "TURN_ID",
    "CODEX_HOME", "TMPDIR", "CLAUDE_CODE_TMPDIR",
})

_log = logging.getLogger(__name__)

#: Files older than this under the bot's own tmp are pruned. mtime based.
TMP_MAX_AGE_SEC = 7 * 24 * 3600
#: pytest basetemp trees (created under TMPDIR by test runs inside a turn) hold
#: many small files per run, so they expire sooner than other tmp content.
PYTEST_TMP_DIR_PREFIX = "pytest-of-"
PYTEST_TMP_MAX_AGE_SEC = 24 * 3600
#: Prune runs at most once a day; this file's mtime is the last run.
TMP_PRUNE_MARKER = ".last-prune"
TMP_PRUNE_INTERVAL_SEC = 24 * 3600


def _prune_dir(path: Path, cutoff: float, *, is_root: bool) -> bool:
    """Deletes files older than cutoff under path, then empty subdirectories
    whose own mtime (read before touching their contents) is older than cutoff.
    Returns True when path itself is left empty. Never follows symlinks."""
    try:
        dir_mtime = path.lstat().st_mtime
        entries = list(os.scandir(path))
    except OSError:
        return False
    empty = True
    for entry in entries:
        entry_path = Path(entry.path)
        try:
            if entry.is_dir(follow_symlinks=False):
                if _prune_dir(entry_path, cutoff, is_root=False):
                    entry_path.rmdir()
                else:
                    empty = False
            else:
                if is_root and entry.name == TMP_PRUNE_MARKER:
                    empty = False
                    continue
                if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    entry_path.unlink()
                else:
                    empty = False
        except OSError:
            empty = False
    return empty and dir_mtime < cutoff


def _prune_pytest_dirs(tmp_dir: Path, cutoff: float) -> None:
    """Applies the shorter pytest cutoff to the pytest-of-* trees directly
    under tmp_dir; the regular pass then removes whatever is still too young."""
    try:
        entries = list(os.scandir(tmp_dir))
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(PYTEST_TMP_DIR_PREFIX):
            continue
        try:
            if entry.is_dir(follow_symlinks=False) and _prune_dir(
                Path(entry.path), cutoff, is_root=False
            ):
                Path(entry.path).rmdir()
        except OSError:
            continue


def prune_bot_tmp(tmp_dir: Path, *, now: float | None = None) -> bool:
    """Once a day, removes 7-day-old files and empty directories under the
    bot's tmp. Returns True when a prune ran. Never raises: a failure here
    must not stop a turn."""
    now = time.time() if now is None else now
    try:
        marker = tmp_dir / TMP_PRUNE_MARKER
        try:
            if now - marker.stat().st_mtime < TMP_PRUNE_INTERVAL_SEC:
                return False
        except FileNotFoundError:
            pass
        # Marker first: a prune that fails halfway is not retried every turn.
        marker.touch()
        os.utime(marker, (now, now))
        _prune_pytest_dirs(tmp_dir, now - PYTEST_TMP_MAX_AGE_SEC)
        _prune_dir(tmp_dir, now - TMP_MAX_AGE_SEC, is_root=True)
        return True
    except Exception:  # noqa: BLE001 - housekeeping must never block a turn
        _log.warning("봇 tmp 정리 실패: %s", tmp_dir, exc_info=True)
        return False


def keep_tmp_dir(path: Path) -> None:
    """Makes path, or renews its mtime so that prune_bot_tmp keeps it.

    A process whose working directory holds no files needs this before it
    starts: a prune in another thread removes an old empty directory, and
    claude exits when its working directory is gone."""
    try:
        os.utime(path)
    except FileNotFoundError:
        path.mkdir(parents=True, exist_ok=True)


def _with_turn_id(
    env: dict[str, str],
    source_env: Mapping[str, str],
    guarded: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Add TURN_ID ("channel:ts") when the runner stamped one: a turn writes it
    as the apply-request marker's second line (reliability/restart.py). Not a
    credential.

    Each valid name in SCA_TURN_ID_ALIASES gets the same value, so a wrapper
    launched from the engine's shell finds the turn under the name it reads.
    An alias never replaces a name the policy owns: anything already in env,
    NON_INTERACTIVE_ENV, or `guarded` (the policy's allowlist, which covers
    guard vars that are unset this turn -- an empty SCA_VERIFY_NESTED is what
    keeps the Stop hook's model verify on). Invalid or owned names are skipped
    rather than failing the turn."""
    turn = source_env.get("TURN_ID")
    if not turn:
        return env
    owned = set(env) | set(NON_INTERACTIVE_ENV) | set(CLAUDE_SYNC_TASKS_ENV) | guarded | _RESERVED_ALIAS_NAMES
    env["TURN_ID"] = turn
    for name in (source_env.get(TURN_ID_ALIASES_ENV) or "").split(","):
        name = name.strip()
        if name and _ALIAS_NAME_RE.fullmatch(name) and name not in owned:
            env[name] = turn
    return env


#: The console script that worker prompts and guard messages tell a turn to run.
CLI_NAME = "slack-cli-agent"
#: Under the state dir; holds only the CLI link, so nothing else of the venv reaches PATH.
CLI_BIN_DIR_NAME = "cli-bin"


def _with_cli_on_path(env: dict[str, str], bin_dir: Path) -> None:
    """Puts this install's CLI first on the turn's PATH. Best effort."""
    script = Path(sys.executable).with_name(CLI_NAME)
    if not script.is_file():
        return
    link = bin_dir / CLI_NAME
    try:
        if not (link.is_symlink() and os.readlink(link) == str(script)):
            bin_dir.mkdir(parents=True, exist_ok=True)
            # Swapped in by rename: concurrent turns build their env at once.
            staged = bin_dir / f".{CLI_NAME}.{uuid.uuid4().hex}"
            staged.symlink_to(script)
            os.replace(staged, link)
    except OSError:
        _log.warning("봇 CLI 링크 생성 실패: %s", link, exc_info=True)
        return
    env["PATH"] = os.pathsep.join(filter(None, (str(bin_dir), env.get("PATH"))))


#: Folders under the user's home where installers put commands. A login shell's profile
#: adds them to PATH; launchd and systemd start the bot without one.
HOME_TOOL_DIRS = (".cargo/bin",)


def _with_home_tools_on_path(env: dict[str, str], home: str) -> None:
    """Appended, so a command already on PATH keeps its priority."""
    if not home:
        return
    path = env.get("PATH", "").split(os.pathsep)
    found = (str(Path(home) / name) for name in HOME_TOOL_DIRS if (Path(home) / name).is_dir())
    env["PATH"] = os.pathsep.join([*path, *(folder for folder in found if folder not in path)])


class EngineEnvironmentPolicy(ABC):
    """Contract for choosing env vars for one engine.

    Allowlist vs. denylist differs per engine, so the base class only
    holds the shared shape and leaves selection to subclasses.
    """

    #: Env var name for the bot's own home path. None means this
    #: engine has no home-path concept, so home_dir is never passed
    #: even if set.
    HOME_ENV_VAR: str | None = None

    #: Login files the engine expects inside its home, as (path under
    #: home_dir, path under the operator's own home) pairs. A fresh
    #: per-bot home has none of them and the engine then fails at answer
    #: time rather than at boot, so preflight reads this.
    #: Paired so the place to copy from cannot drift from the place it
    #: goes. Empty means the engine keeps credentials elsewhere.
    CREDENTIAL_FILES: tuple[tuple[str, str], ...] = ()

    #: Login files the engine may keep inside its home but can do without,
    #: because it also reads the same login from the OS keychain. Same pair
    #: shape as CREDENTIAL_FILES. Absence is not a boot failure; a file that
    #: is there is still checked for its permissions, since a copy readable
    #: by others is a leak whether the engine needs it or not.
    OPTIONAL_CREDENTIAL_FILES: tuple[tuple[str, str], ...] = ()

    def __init__(self, profile_name: str, home_dir: Path | None = None) -> None:
        if home_dir is not None and self.HOME_ENV_VAR is None:
            raise ConfigError(
                f"{profile_name} 프로필: 이 엔진은 봇별 홈을 지원하지 않는다. "
                "home_dir 을 지우거나 다른 엔진을 쓴다"
            )
        self.profile_name = profile_name
        self.home_dir = home_dir
        #: The bot's own tmp (<state_dir>/tmp), set by create_environment_policy.
        #: None leaves TMPDIR to the parent process (tests, bare policies).
        self.tmp_dir: Path | None = None

    def _tmp_env(self, *, claude: bool = False) -> dict[str, str]:
        """TMPDIR (and CLAUDE_CODE_TMPDIR for claude) pointing at the bot's tmp.

        claude ignores TMPDIR alone and writes background-task output under
        CLAUDE_CODE_TMPDIR/claude-<uid>/<cwd slug>/<session>/tasks/.
        Creating and pruning are best effort."""
        if self.tmp_dir is None:
            return {}
        try:
            self.tmp_dir.mkdir(parents=True, exist_ok=True)
            prune_bot_tmp(self.tmp_dir)
        except OSError:
            _log.warning("봇 tmp 생성 실패: %s", self.tmp_dir, exc_info=True)
        env = {"TMPDIR": str(self.tmp_dir)}
        env["SCA_STATE_DIR"] = str(self.tmp_dir.parent)
        if claude:
            env["CLAUDE_CODE_TMPDIR"] = str(self.tmp_dir)
        return env

    def build(self, source_env: Mapping[str, str]) -> dict[str, str]:
        """Env vars to pass to this engine's process. source_env is read, never mutated."""
        env = self._base_env(source_env)
        if self.HOME_ENV_VAR and self.home_dir is not None:
            env[self.HOME_ENV_VAR] = str(self.home_dir)
        if RIPGREP_CONFIG_FILE.is_file():
            env.setdefault("RIPGREP_CONFIG_PATH", str(RIPGREP_CONFIG_FILE))
        if (CURL_HOME_DIR / ".curlrc").is_file():
            env.setdefault("CURL_HOME", str(CURL_HOME_DIR))
        # source_env's HOME: a policy may have pinned env["HOME"] to the bot's own home.
        _with_home_tools_on_path(env, source_env.get("HOME", ""))
        if self.tmp_dir is not None:
            _with_cli_on_path(env, self.tmp_dir.parent / CLI_BIN_DIR_NAME)
        return env

    @abstractmethod
    def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]: ...


#: The guard facts the PreToolUse hook of codex and agy reads (guard/pretool/
#: engine_hook): whether this is an owner turn and which names the payment
#: guards protect. SCA_UPLOAD_OUTBOX is where the slack-upload script leaves
#: files (slack/upload_outbox.py). None is a credential. Every other guard
#: variable stays claude-only.
_ENGINE_HOOK_VARS = ("SCA_OWNER_TURN", "SCA_PROFILE_EDIT_TURN", "SCA_PAYMENT_GUARD", "SCA_UPLOAD_OUTBOX")


def _with_hook_guard_vars(env: dict[str, str], source_env: Mapping[str, str]) -> dict[str, str]:
    for key in _ENGINE_HOOK_VARS:
        if key in source_env:
            env[key] = source_env[key]
    return env


class CodexEnvironmentPolicy(EngineEnvironmentPolicy):
    """Codex's process environment — allowlist."""

    HOME_ENV_VAR = "CODEX_HOME"
    CREDENTIAL_FILES = (("auth.json", ".codex/auth.json"),)

    def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
        # HOME itself, not just CODEX_HOME, is pinned to this bot's home
        # when one is configured. Otherwise a parent process whose HOME
        # points at a different bot's directory (or a person's own home)
        # leaks that path into this bot's process even though CODEX_HOME
        # is correctly overridden below by build().
        home = str(self.home_dir) if self.home_dir is not None else source_env.get("HOME", "")
        return _with_hook_guard_vars(_with_turn_id({
            "PATH": source_env.get("PATH", "/usr/bin:/bin"),
            "LANG": source_env.get("LANG", "ko_KR.UTF-8"),
            "HOME": home,
            # Helper scripts the bot invokes need to know which bot
            # they're running as — without this, they'd pick the wrong
            # bot's token and channel config.
            "BOT_PROFILE": self.profile_name,
            **self._tmp_env(),
            **NON_INTERACTIVE_ENV,
        }, source_env, _GUARD_VAR_NAMES), source_env)


class GeminiEnvironmentPolicy(EngineEnvironmentPolicy):
    """agy's process environment — allowlist, same shape as Codex's.

    agy has no env var for relocating its config directory — it always reads
    ~/.gemini/. Isolation per bot means overwriting HOME itself, so this
    is the one policy where HOME_ENV_VAR is "HOME" rather than an
    engine-specific var name.
    """

    HOME_ENV_VAR = "HOME"
    _AGY_TOKEN = ".gemini/antigravity-cli/antigravity-oauth-token"
    #: Optional, not required: agy falls back to the macOS keychain
    #: ("Antigravity Safe Storage") when the file is absent, and the keychain
    #: is per-login-user so overwriting HOME does not cut it off. Requiring the
    #: file would fail preflight for a keychain-only login.
    OPTIONAL_CREDENTIAL_FILES = ((_AGY_TOKEN, _AGY_TOKEN),)

    def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
        return _with_hook_guard_vars(_with_turn_id({
            "PATH": source_env.get("PATH", "/usr/bin:/bin"),
            "LANG": source_env.get("LANG", "ko_KR.UTF-8"),
            "HOME": source_env.get("HOME", ""),
            "BOT_PROFILE": self.profile_name,
            **self._tmp_env(),
            **NON_INTERACTIVE_ENV,
        }, source_env, _GUARD_VAR_NAMES), source_env)


#: Set on a turn's engine_env when account rotation is on, so a missing token
#: file means "use the keychain login" instead of the launcher token.
STRICT_ACCOUNT_ENV = "SCA_CLAUDE_ACCOUNT_STRICT"

#: Set on a turn's engine_env by account rotation to the account this very
#: call runs on. It wins over CLAUDE_ACCOUNT_FILE, which is shared by every
#: concurrent turn and may name another account by the time the process starts.
ACCOUNT_PIN_ENV = "SCA_CLAUDE_ACCOUNT_PIN"


def _account_file_token(source_env: Mapping[str, str]) -> tuple[str, str | None] | None:
    """Re-read the Claude subscription token named by CLAUDE_ACCOUNT_FILE, per turn.

    The token is looked up as <dir>/<name> in each directory of
    CLAUDE_TOKEN_DIRS (colon-separated) on every turn, so an external switcher
    only rewrites that one file. Any miss keeps the launcher's token. The token
    value is never logged. Returns (account name, token).

    With STRICT_ACCOUNT_ENV set (account rotation on), a name with no token
    file returns (name, None): that account runs on the keychain login, and the
    launcher token must not leak into it. A pinned name implies the same, so a
    helper process that only carries the pin behaves like the main run.
    """
    account_file = source_env.get("CLAUDE_ACCOUNT_FILE")
    token_dirs = source_env.get("CLAUDE_TOKEN_DIRS")
    pinned = (source_env.get(ACCOUNT_PIN_ENV) or "").strip()
    strict = bool(source_env.get(STRICT_ACCOUNT_ENV)) or bool(pinned)
    if not token_dirs or not (pinned or account_file):
        return None
    if pinned:
        name = pinned
    else:
        try:
            name = Path(str(account_file)).read_text(encoding="utf-8").strip()
        except OSError:
            return None
    if not name or "/" in name or name.startswith("."):
        return None
    for d in token_dirs.split(":"):
        if not d:
            continue
        try:
            token = (Path(d) / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if token:
            return name, token
    return (name, None) if strict else None


class ClaudeEnvironmentPolicy(EngineEnvironmentPolicy):
    """Claude's process environment — allowlist, same shape as Codex/Gemini.

    CLAUDE_CODE_OAUTH_TOKEN is explicitly carried through so the OAuth
    subscription auth path keeps working.
    """

    #: Vars beyond the fixed PATH/LANG/HOME/BOT_PROFILE set that are
    #: individually let through when present, because the engine needs
    #: them to function. Values are still read from source_env, not
    #: hardcoded — only the key names are an allowlist.
    ADDITIONAL_ALLOWED_VARS: frozenset[str] = frozenset({
        "CLAUDE_CODE_OAUTH_TOKEN",
        # Without USER the CLI reports "Not logged in · Please run /login"
        # even with HOME set.
        "USER",
        # guard/finish_review.py's built-in Stop hook reads these to decide
        # block vs. release and to resolve whether the current channel
        # requires an advisor call or a code lookup before a doc-based answer.
        # Read-only facts the hook needs, not credentials.
        "TURN_DEADLINE",
        "TURN_DEADLINE_MONO",
        # The wrap-up margin the PreToolUse guard subtracts, and Claude Code's
        # own Bash timeout ceiling for this turn.
        "TURN_WRAPUP_SEC",
        "BASH_MAX_TIMEOUT_MS",
        "BASH_DEFAULT_TIMEOUT_MS",
        # MCP tool-call and WebFetch limits; defaulted below when the parent
        # sets none.
        "MCP_TOOL_TIMEOUT",
        "CLAUDE_CODE_WEBFETCH_DEADLINE_MS",
        "CLAUDE_CODE_WEBFETCH_SILENCE_MS",
        "POST_CHANNEL",
        "TURN_TIER",
        # guard/posttool/steering: the running job's inbox file.
        "SCA_STEERING_INBOX",
        "ADVISOR_CHANNELS",
        "ADVISOR_ACTIVE",
        "ADVISOR_MODEL",
        "CODE_FIRST_CHANNELS",
        # finish_review.named_turn: the owner's display name. A name, not a credential.
        "OWNER_NAME",
        # guard/pending_ledger: "0" turns the cross-turn ledger chain off.
        "SCA_PENDING_LEDGER",
        # guard/payment_config: JSON of settings.payment_guard, the names the payment guards protect.
        "SCA_PAYMENT_GUARD",
        # The turn's tool list has Agent or Task, so guard hooks may name the
        # profile's subagents.
        "AGENT_DELEGATION",
        # guard/main_direct: tools the turn's workers hold, which the main may call itself.
        "SCA_MAIN_DIRECT",
        # guard/pretool/main_direct_guard: paths of this request's attached images.
        "SCA_ATTACHED_IMAGES",
        # guard/plan_steps: replan model override (default haiku).
        "SCA_PLAN_MODEL",
        # guard/pretool/scan_guard: os.pathsep-separated paths macOS does not gate (settings.tcc_exempt_paths).
        "SCA_TCC_EXEMPT_PATHS",
        # guard/short_call: set on a turn that only calls, greets or reacts.
        "SCA_PLAN_SHORT_CALL",
        # Stop hook model verify toggle and model (finish_review.
        # resolve_verify_settings). On by default; these only override.
        "SCA_FINISH_VERIFY",
        "SCA_FINISH_VERIFY_MODEL",
        # Set inside the nested verify claude so its own run never re-verifies.
        "SCA_VERIFY_NESTED",
        # Stop hook block caps and rule modes (finish_review.resolve_rule_caps,
        # resolve_rewrite_budget, resolve_rule_modes).
        "SCA_FINISH_VERIFY_MAX_BLOCKS",
        "SCA_FINISH_REWRITE_BUDGET",
        "SCA_FINISH_RULE_MODES",
        "SCA_FINISH_QUALITY_MODE",
        # Path of the temp file holding this turn's loaded knowledge text,
        # written by EngineRunner for the Stop hook's verify. A path, not a
        # credential.
        "SCA_FINISH_KNOWLEDGE_FILE",
        # engine/turn_files: the session's prompt manifest and this call's prompt
        # sha, for the Langfuse hook. A path and a hash.
        "SCA_PROMPT_MANIFEST",
        "SCA_PROMPT_SENT_SHA256",
        # guard/figurative.Precompute: where the Stop hook leaves its
        # figurative verdict, the channel mode, length floor, model and time
        # limit. A path, a word and numbers, not credentials.
        "SCA_FIGURATIVE_OUT",
        "SCA_FIGURATIVE_MODE",
        "SCA_FIGURATIVE_MIN_CHARS",
        "SCA_FIGURATIVE_MODEL",
        "SCA_FIGURATIVE_TIMEOUT",
        # Where the self-restart guard points a turn instead (apply-request
        # marker) and which labels it treats as the bot itself. Paths and
        # launchd labels, not credentials.
        "RESTART_GUARD_MARKER",
        "RESTART_GUARD_LABELS",
        "RESTART_GUARD_SERVICES",
        # core/owner_turn: equals TURN_ID on an owner turn, absent otherwise.
        # Not a credential.
        "SCA_OWNER_TURN",
        # core/owner_turn: equals TURN_ID on a listed bot's delegated turn. Not a credential.
        "SCA_PROFILE_EDIT_TURN",
        # slack/upload_outbox: where the slack-upload script leaves files. A path.
        "SCA_UPLOAD_OUTBOX",
        # Epoch seconds the bot began the request, for the engine's trace hook.
        "SCA_REQUEST_RECEIVED_AT",
        # Trace id the engine's trace hook gives the turn span (langfuse_stage_spans).
        "SCA_LANGFUSE_TRACE_ID",
        # Record-only gemini shadow verdict and work kind, for the trace hook's tags.
        "SCA_GEMINI_SHADOW",
        "SCA_WORK_KIND",
        # Read-only switch `profile get` reports. Not a credential.
        "SCA_GEMINI_WORKER",
        # Wrapper settings the gemini worker's agy-run reads. Not credentials.
        "SCA_AGY_TIMEOUT_SEC",
        "SCA_AGY_MAX_CHARS",
        "SCA_AGY_BINARY",
        # TURN_ID ("channel:ts") and its aliases go through _with_turn_id().
    })

    #: Empty on purpose: claude keeps its subscription credentials in the
    #: macOS keychain and CLAUDE_CODE_OAUTH_TOKEN, not under its home.
    CREDENTIAL_FILES: tuple[tuple[str, str], ...] = ()

    def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
        env = {
            "PATH": source_env.get("PATH", "/usr/bin:/bin"),
            "LANG": source_env.get("LANG", "ko_KR.UTF-8"),
            "HOME": source_env.get("HOME", ""),
            "BOT_PROFILE": self.profile_name,
        }
        for key in self.ADDITIONAL_ALLOWED_VARS:
            if key in source_env:
                env[key] = source_env[key]
        account = _account_file_token(source_env)
        if account:
            # Claude Code drops CLAUDE_CODE_OAUTH_TOKEN from its Bash children;
            # a shell-side claude wrapper picks the same token by this name.
            env["CLAUDE_ACCOUNT"] = account[0]
            if account[1] is None:
                env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
            else:
                env["CLAUDE_CODE_OAUTH_TOKEN"] = account[1]
        env.setdefault("MCP_TOOL_TIMEOUT", DEFAULT_MCP_TOOL_TIMEOUT_MS)
        env.setdefault("CLAUDE_CODE_WEBFETCH_DEADLINE_MS", DEFAULT_WEBFETCH_DEADLINE_MS)
        env.setdefault("CLAUDE_CODE_WEBFETCH_SILENCE_MS", DEFAULT_WEBFETCH_SILENCE_MS)
        env.update(self._tmp_env(claude=True))
        env.update(NON_INTERACTIVE_ENV)
        env.update(CLAUDE_SYNC_TASKS_ENV)
        return _with_turn_id(env, source_env, self.ADDITIONAL_ALLOWED_VARS)

    def build(self, source_env: Mapping[str, str]) -> dict[str, str]:
        """The Glob and Grep tools read RIPGREP_CONFIG_FILE only when they run an installed rg."""
        env = super().build(source_env)
        if shutil.which("rg", path=env["PATH"]):
            env["USE_BUILTIN_RIPGREP"] = "0"
        return env


#: Guard and turn-fact var names the built-in hooks read (finish_review,
#: turn_budget). Codex and Gemini do not pass them through, but an alias must
#: not mint one there either: the names mean the same thing to any hook.
_GUARD_VAR_NAMES = ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS


class EngineEnvironmentPolicyRegistry:
    """Registry of env-var policy classes by engine name.

    Same pattern as EngineRegistry in engine/registry.py. This repo
    aims to be a general-purpose utility, not tied to one
    organization, so policy classes aren't hardcoded into a dict
    literal here — register() keeps it open to extension.
    """

    def __init__(self) -> None:
        self._classes: dict[str, type[EngineEnvironmentPolicy]] = {}

    def register(self, name: str, policy_class: type[EngineEnvironmentPolicy]) -> None:
        """Registers a policy class for an engine name. Overwrites an existing registration."""
        self._classes[name] = policy_class

    def unregister(self, name: str) -> None:
        """Removes a registration; no-op if the name isn't there.

        Used to clean up a policy a test registered, so it doesn't
        leak into the next test. Any test using the module-level
        ``registry`` mutable singleton must restore it in a finally
        block.
        """
        self._classes.pop(name, None)

    def create(
        self, name: str, profile_name: str, home_dir: Path | None,
    ) -> EngineEnvironmentPolicy:
        cls = self._classes.get(name)
        if cls is None:
            known = ", ".join(sorted(self._classes)) or "없음"
            raise ConfigError(f"엔진 {name} 의 환경 변수 정책이 없다. 등록된 엔진: {known}")
        return cls(profile_name=profile_name, home_dir=home_dir)

    def policy_class(self, name: str) -> type[EngineEnvironmentPolicy] | None:
        """For callers that need a policy's declarations without building one —
        preflight reads CREDENTIAL_FILES before any engine process exists."""
        return self._classes.get(name)

    def known_names(self) -> list[str]:
        return sorted(self._classes)


def _build_default_registry() -> EngineEnvironmentPolicyRegistry:
    default_registry = EngineEnvironmentPolicyRegistry()
    default_registry.register("codex", CodexEnvironmentPolicy)
    default_registry.register("claude", ClaudeEnvironmentPolicy)
    default_registry.register("gemini", GeminiEnvironmentPolicy)
    return default_registry


#: This module's default registry, used by create_environment_policy().
#: Extend via registry.register(name, policy_class) rather than
#: editing this module's dict literal.
registry = _build_default_registry()


def create_environment_policy(
    engine_name: str, profile_name: str, home_dir: Path | None,
    tmp_dir: Path | None = None,
) -> EngineEnvironmentPolicy:
    """Creates the right policy for an engine name.

    Keeps the existing signature used by core/application.py; the
    actual lookup is delegated to the module-level registry.
    """
    policy = registry.create(engine_name, profile_name=profile_name, home_dir=home_dir)
    policy.tmp_dir = tmp_dir
    return policy


def turn_budget_env(
    timeout_sec: float, *, now_wall: float, now_monotonic: float,
) -> dict[str, str]:
    """The turn deadline as env vars for the engine child process.

    The engine's own Stop hook (guard/finish_review.time_left) and the Bash
    PreToolUse guard (guard/pretool/turn_budget) both read TURN_DEADLINE_MONO
    first (sleep-proof, system-wide monotonic clock) and fall back to
    TURN_DEADLINE (wall clock). Both are absolute epochs, not durations, so a
    child that re-reads them mid-turn still computes the right remaining time.

    ClaudeEnvironmentPolicy's allowlist already carries both names through, so
    stamping them here is all the child needs to finish inside its budget
    rather than being killed mid-write at timeout.

    A single Bash call may not use the wrap-up margin, so Claude Code's Bash
    ceiling is the budget minus that margin, floored at 60 s. The default
    for a call that names no timeout is the lower of that ceiling and
    BASH_DEFAULT_TIMEOUT_CAP_SEC.
    """
    usable = max(int(timeout_sec) - TURN_WRAPUP_SEC, 60)
    return {
        "TURN_DEADLINE": str(now_wall + timeout_sec),
        "TURN_DEADLINE_MONO": str(now_monotonic + timeout_sec),
        "TURN_WRAPUP_SEC": str(TURN_WRAPUP_SEC),
        "BASH_MAX_TIMEOUT_MS": str(usable * 1000),
        "BASH_DEFAULT_TIMEOUT_MS": str(min(usable, BASH_DEFAULT_TIMEOUT_CAP_SEC) * 1000),
    }
