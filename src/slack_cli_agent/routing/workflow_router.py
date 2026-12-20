"""Rule router that picks a workflow from the request text and context.

Pure function. The pipeline records the result on every request row; it changes
a turn only for the workflows a profile lists (routing/route_activation).

Decision order:

1. Explicit prefix (the PREFIXES keys). Used only at the very start of the text
   (after mentions). Slack `/` collides with slash commands, so it is not used.
2. Keyword rules. In RULES order, the first workflow that hits wins.
3. Thread follow-up: if no rule hits and the previous bot answer's workflow is
   not deep, inherit it.
4. followup: a thread-resume turn (an earlier bot answer exists in the thread)
   with no rule hit and a short utterance (at most `FOLLOWUP_MAX_CHARS`, no
   URL). A new target noun hits the keyword rules of step 2 first, so followup
   is left for short remarks with no new target.
5. Channel default: used only if the caller's mapping has one.
6. Nothing hit: deep, matched=False.

Keyword matching reuses `core.mcp_routing._matches`: case-insensitive
substring, and a `re:` prefix makes it a regex.

Bot names come from the profile (`call_names`, `other_bot_names`), never from
this module. A rule pattern holds `<<SELF>>` / `<<BOTS>>` slots that expand to
those names; the reason string keeps the slot form so it reads the same on
every bot.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache

from slack_cli_agent.core.mcp_routing import _matches

#: Bump on every rule change so shadow records show which rule version produced them.
ROUTER_VERSION = "rule-v6"
DEFAULT_WORKFLOW = "deep"

WEB_LOOKUP = "web-lookup"
BOT_MAINTENANCE = "bot-maintenance"
PERSONAL_DEEP = "personal-deep"
FOLLOWUP = "followup"
#: Shadow-only: recorded beside the workflow, never returned as workflow_id.
GEMINI_WORKER = "gemini-worker"

#: Max characters to count as followup (after mention removal and whitespace
#: cleanup). Basis: router-backfill/REPORT.md.
FOLLOWUP_MAX_CHARS = 30

#: Fixed prefixes. `!<call name>` for each of the bot's own call names is
#: added per bot and goes to BOT_MAINTENANCE.
PREFIXES: dict[str, str] = {
    "!웹": WEB_LOOKUP,
    "!깊게": DEFAULT_WORKFLOW,
}

#: Expands to the bot's own call names, each followed by `|`; empty when none.
SELF_SLOT = "<<SELF>>"
#: Expands to the other bots' names, each followed by `|`; empty when none.
BOTS_SLOT = "<<BOTS>>"

#: (workflow, pattern list). Earlier entries win. Bot maintenance goes first so
#: it wins even with words like weather mixed in; own records precede outside info.
RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (BOT_MAINTENANCE, (
        "re:(<<SELF>>봇|에이전트).{0,12}(설정|지침|말투|페르소나|프롬프트|코드|소스|재기동|재시작|업데이트|고쳐|수정|개선)",
        "re:(어드민|admin)\\s*채널로\\s*설정",
        "re:모델.{0,4}(변경|바꿔|바꾸)",
        "re:(재기동|재시작)\\s*(해|하|시켜)",
        "re:페르소나|persona\\.md|channels\\.json",
        "re:채널(별|마다).{0,8}설정",
        "re:멘션\\s*없이.{0,8}(답|응답|대답)",
        "re:(이모지|리액션|진행\\s*표시|응답\\s*형식|끝줄|말투|문체).{0,25}(문제|고쳐|해결|개선|바꿔|켜|꺼)",
        "re:(<<SELF>><<BOTS>>봇|에이전트)(가|이|은|는)?\\s*(대답|응답|답)\\s*(을\\s*)?(안|못)",
    )),
    (PERSONAL_DEEP, (
        "re:내\\s*(개발\\s*)?(성향|이력서?|경력|철학|서사|과거|메일|메모|노트|일정|캘린더|구글\\s*캘린더|개인\\s*캘린더|스타일|습관|기록|드라이브)",
        "re:내가\\s*(예전|과거|지난|전에|이전)",
        "re:네가\\s*아는\\s*내",
        "re:애플\\s*메모|애플\\s*노트|옵시디언|obsidian",
        "캘린더",
        "re:이력서|레쥬메|resume",
        "re:커리어\\s*관련\\s*(은|는|자료|내용|진행)",
        "re:메일(에서|에)?\\s*.{0,15}(확인|조회|찾아|있었)",
    )),
    (WEB_LOOKUP, (
        "날씨", "기온", "미세먼지", "일기예보",
        "환율", "주가", "시세", "코스피", "코스닥", "나스닥", "비트코인", "이더리움",
        "뉴스",
        "re:(웹|인터넷)\\s*검색|구글링|검색해(서|줘|봐)",
        "re:최신\\s*(버전|소식|릴리스)",
    )),
)



def _alternatives(names: Sequence[str]) -> str:
    return "".join(re.escape(name) + "|" for name in names)


@lru_cache(maxsize=8)
def _prefixes(call_names: tuple[str, ...]) -> tuple[dict[str, str], re.Pattern[str]]:
    table = {**PREFIXES, **{"!" + name: BOT_MAINTENANCE for name in call_names}}
    keys = sorted(table, key=len, reverse=True)
    pattern = re.compile(
        r"^(?P<lead>\s*(?:<@[A-Z0-9]+>\s*)*)(?P<prefix>" + "|".join(map(re.escape, keys)) + r")(?=\s|$)"
    )
    return table, pattern


@lru_cache(maxsize=8)
def _rules(
    call_names: tuple[str, ...], other_bot_names: tuple[str, ...],
) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """(workflow, ((template, expanded pattern), ...)) for one bot's names."""
    own, others = _alternatives(call_names), _alternatives(other_bot_names)
    return tuple(
        (workflow, tuple((p, p.replace(SELF_SLOT, own).replace(BOTS_SLOT, others)) for p in patterns))
        for workflow, patterns in RULES
    )


_MENTION_RE = re.compile(r"<@[A-Z0-9]+>")


def _is_short_followup(text: str) -> bool:
    body = re.sub(r"\s+", " ", _MENTION_RE.sub("", text)).strip()
    return bool(body) and len(body) <= FOLLOWUP_MAX_CHARS and "://" not in body


@dataclass(frozen=True)
class ThreadContext:

    has_prior_bot_reply: bool = False
    prior_workflow: str = ""


#: Work kind -> patterns for the gemini-worker shadow. Earlier kinds win.
GEMINI_KINDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("youtube", (
        "re:(youtube\\.com/(watch|shorts|live)|youtu\\.be/)",
        "re:유튜브.{0,20}(요약|정리)|(요약|정리).{0,20}유튜브",
    )),
    ("note", ("re:(학습|공부)?\\s*노트.{0,6}(초안|써|작성)|노트\\s*초안",)),
    ("research", ("re:(리서치|조사)(해|하|좀|\\s*(해|부탁))|넓게\\s*(검색|조사)|자료\\s*(조사|수집)",)),
)

#: Personal-material signals. Any hit takes the request out of the shadow.
GEMINI_EXCLUDE: tuple[str, ...] = (
    "re:메일|이메일|캘린더|일정|이력서|레쥬메|resume|소송|재판|private|프라이빗",
    "re:내\\s*(메모|노트|드라이브|기록)|옵시디언|obsidian|볼트|vault",
)


def gemini_shadow(text: str) -> str:
    """The work kind the gemini worker would take, or "" (record only)."""
    if not text.strip() or any(_matches(p, text) for p in GEMINI_EXCLUDE):
        return ""
    for kind, patterns in GEMINI_KINDS:
        if any(_matches(p, text) for p in patterns):
            return kind
    return ""


@dataclass(frozen=True)
class RouteDecision:
    workflow_id: str
    router_version: str
    reason: str
    matched: bool
    #: GEMINI_WORKER on a shadow hit, else "". Never changes workflow_id.
    shadow_workflow: str = ""
    shadow_kind: str = ""

    def shadow_fields(self) -> dict[str, str]:
        return {"route_shadow_workflow": self.shadow_workflow, "route_shadow_kind": self.shadow_kind}


def _decision(workflow: str, reason: str, matched: bool, text: str = "") -> RouteDecision:
    kind = gemini_shadow(text)
    return RouteDecision(workflow, ROUTER_VERSION, reason, matched, GEMINI_WORKER if kind else "", kind)


def strip_prefix(text: str, call_names: Sequence[str] = ()) -> str:
    m = _prefixes(tuple(call_names))[1].match(text)
    if not m:
        return text
    rest = text[m.end():].lstrip()
    return (m.group("lead").strip() + " " + rest).strip() if m.group("lead").strip() else rest


def route(
    text: str,
    channel_id: str = "",
    thread: ThreadContext | None = None,
    channel_defaults: Mapping[str, str] | None = None,
    *,
    call_names: Sequence[str] = (),
    other_bot_names: Sequence[str] = (),
) -> RouteDecision:
    prefixes, prefix_re = _prefixes(tuple(call_names))
    m = prefix_re.match(text)
    if m:
        prefix = m.group("prefix")
        return _decision(prefixes[prefix], f"prefix:{prefix}", True, text)
    if text.strip():
        for workflow, patterns in _rules(tuple(call_names), tuple(other_bot_names)):
            for template, pattern in patterns:
                if _matches(pattern, text):
                    return _decision(workflow, f"rule:{workflow}:{template}", True, text)
    if (
        thread is not None
        and thread.has_prior_bot_reply
        and thread.prior_workflow
        and thread.prior_workflow != DEFAULT_WORKFLOW
    ):
        return _decision(thread.prior_workflow, f"thread-inherit:{thread.prior_workflow}", True, text)
    if thread is not None and thread.has_prior_bot_reply and _is_short_followup(text):
        return _decision(FOLLOWUP, "followup:short-resumed", True, text)
    if channel_defaults and channel_id in channel_defaults:
        return _decision(channel_defaults[channel_id], f"channel-default:{channel_id}", True, text)
    return _decision(DEFAULT_WORKFLOW, "no-rule", False, text)
