"""Detects the [[WATCH:]] tag and empty follow-up promises without one.

`ELAPSED_LINE`/`ELAPSED_MODEL_LINE` actually live in `core.markers` (the
Slack layer needs them too and shouldn't depend on the guard layer), but are
re-exported here to keep existing `guard.watch.ELAPSED_LINE` imports working.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import ClassVar

# Re-exported so a duplicate regex doesn't drift out of sync.
from slack_cli_agent.core.markers import (
    BLOCK_LEAD,
    CONTINUE_RE,
    ELAPSED_LINE,
    ELAPSED_MODEL_LINE,
    TAG_LINE_END,
    TAG_LINE_LEAD,
    TAIL_TAGS,
    WATCH_ACTION_LEAD,
    has_signal_line,
    search_tail_tag,
)
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.guard.base import GuardContext, GuardResult, OutputGuard, RerunRequest

# Declared to make the re-export explicit; otherwise linters flag it as unused.
__all__ = ["ELAPSED_LINE", "ELAPSED_MODEL_LINE"]

log = logging.getLogger(__name__)

# Internal markers the model returns with its check result; never shown to the user.
WATCH_DONE_TAG = "[[WATCH_DONE]]"
WATCH_STILL_TAG = "[[WATCH_STILL]]"
# The model's own verdict that a completion report it's about to write has
# already been said in the thread by the time the check ran. Never shown to
# the user either.
WATCH_SUPERSEDED_TAG = "[[WATCH_SUPERSEDED]]"
# Reaction left on a watched message. Kept distinct from in-progress/done
# marks so a completed watch isn't picked up again as unfinished.
WATCH_MARK_EMOJI = "mag"
# Only the final line counts, to avoid picking up a watch mention elsewhere in
# the body. The optional `@YYYY-MM-DD` group is a deadline: the model names a
# date and the watch isn't checked before it arrives. Without it a week-long
# promise gets polled for nothing.
# Marker lines after the description are captured in `trailing` and kept on
# strip. Blank lines and `*` bold wrappers may sit between them. The description
# starts and ends on a non-space char and the leading run is possessive, so no two
# whitespace quantifiers can split one run between them.
WATCH_RE = re.compile(
    rf"\n{{0,2}}(?P<lead>{BLOCK_LEAD})?"
    r"\[\[WATCH(?:@(?P<due>\d{4}-\d{2}-\d{2}))?:\s*+"
    r"(?P<desc>(?!\]\])\S(?:(?:(?!\]\]).)*?(?<=\S))?)\s*\]\]"
    r"(?(lead)[ \t*]*(?![ \t*])|[ \t]*(?![ \t]))"
    rf"(?P<trailing>{TAIL_TAGS})\s*\Z",
    re.DOTALL,
)


_NOWATCH_LINE_RE = re.compile(rf"^{TAG_LINE_LEAD}\[\[NOWATCH\]\]{TAG_LINE_END}$", re.MULTILINE)


def watch_due_at(due: str | None) -> float | None:
    """Turns a `[[WATCH@YYYY-MM-DD: ...]]` date into that day's 9am KST, as an epoch timestamp.

    Only the date matters, not the hour: the deadline means "around the start of
    that business day". A malformed date falls back to no deadline, because losing
    the promise entirely is worse than checking it without one.
    """
    if not due:
        return None
    try:
        return datetime.strptime(due, "%Y-%m-%d").replace(hour=9, tzinfo=KST).timestamp()
    except ValueError:
        log.warning("감시 기한 형식이 틀렸다. 기한 없이 등록한다 : %s", due)
        return None


#: A check time written in the watch sentence: the particle after it must mean "at", "after"
#: or "from". One that means "until" or "before" names a time limit, not a time to look.
_STATED_TIME_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})(?:\([월화수목금토일]\))?[ T](\d{2}:\d{2})(?::\d{2})?(?:\s*KST)?\s*(?:에|이후|부터)"
)


def stated_check_times(desc: str) -> list[float]:
    """The KST check times written in a watch description, as sorted epoch timestamps."""
    times: set[float] = set()
    for day, clock in _STATED_TIME_RE.findall(desc or ""):
        try:
            at = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M").replace(tzinfo=KST)
        except ValueError:
            continue
        times.add(at.timestamp())
    return sorted(times)


def held_until(desc: str, last_run: float | None, now: float) -> float | None:
    """The stated time an undecided watch waits for, or None when it may be checked now.

    Each stated time that has passed gets one check before the wait for the next one starts.
    """
    times = stated_check_times(desc)
    upcoming = [t for t in times if t > now]
    if not upcoming:
        return None
    passed = [t for t in times if t <= now]
    if passed and (last_run is None or last_run < passed[-1]):
        return None
    return upcoming[0]


def watch_next_check_at(due_at: float | None, now: float, eta_sec: float) -> float:
    """Latest time the first check runs. The reply's ETA line and the stored
    `report_due_at` both come from here so the two never drift apart."""
    return (due_at if due_at is not None and due_at > now else now) + eta_sec


def format_watch_time(at: float, now: float) -> str:
    """HH:MM, with the date added when `at` is not today (KST)."""
    stamp = datetime.fromtimestamp(at, tz=KST)
    same_day = stamp.date() == datetime.fromtimestamp(now, tz=KST).date()
    return stamp.strftime("%H:%M" if same_day else "%m-%d %H:%M")


# Long, distinguishing identifier tokens only (dag_id, run_id, ticket keys).
# Ordinary words show up in any watch description and can't tell targets apart.
_WATCH_TARGET_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:+-]{9,}")


def _watch_target_keys(desc: str) -> set[str]:
    return {t.lower() for t in _WATCH_TARGET_TOKEN_RE.findall(desc or "")}


def same_watch_target(a: str, b: str) -> bool:
    """Whether two watch descriptions point at the same thing.

    Same target means the wording got updated but most identifying tokens
    survived; different targets share almost none. Descriptions with no
    qualifying token (plain Korean sentences, mostly) never match — there's
    nothing to compare.
    """
    ka, kb = _watch_target_keys(a), _watch_target_keys(b)
    if not ka or not kb:
        return False
    return len(ka & kb) / len(ka | kb) >= 0.5


def distinct_watch_targets(a: str, b: str) -> bool:
    """Whether two watch descriptions clearly name different things.

    True only when both carry identifying tokens and share none -- two
    different dag runs in one thread, say. Plain sentences, or one side
    with no token, are not proof of a different target.
    """
    ka, kb = _watch_target_keys(a), _watch_target_keys(b)
    return bool(ka) and bool(kb) and not (ka & kb)

# Without the [[WATCH: ...]] tag nothing gets queued and no one actually
# follows up, so this is caught in code instead of relying on the prompt alone.
# The two groups must meet on one line so a condition and an unrelated verb in
# a later paragraph don't pair up.
PROMISE_WITHOUT_WATCH_RE = re.compile(
    r"(지켜보|끝나면|완료되면|확인되면|반영되면|반영후|배포\s*후|결과가\s*나오"
    r"|나오는\s*대로|돌고\s*있|들어오는\s*대로|회신이\s*(들어오|오)|나오면)"
    r"[^\n]{0,60}?(보고|말씀|알려|다시\s*답|올리|공유|정리해|전달|내겠|드리겠)"
    r"|(이후|앞으로|이어서|계속)[^\n]{0,40}?(돌리|진행하|이어가|처리하|작업하|조사하|살펴보)겠"
    r"|(올릴|공유할|보고할|알릴|안내할|공유|보고|안내|전달)\s?예정"
    r"|(이후|앞으로|이어서|계속)[^\n]{0,40}?(진행|조사|처리|작업|확인)\s?예정"
)


def _mask_quotes_and_code(text: str) -> str:
    """Blanks `>` quote lines and fenced code, keeping every offset.

    Wording inside a quoted example is not the bot's own promise. Spaces keep
    the length, so a match position maps straight back onto the original text.
    """
    out: list[str] = []
    in_code = False
    for line in (text or "").split("\n"):
        stripped = line.lstrip()
        if stripped.startswith("```"):
            in_code = not in_code
            out.append(" " * len(line))
        elif in_code or stripped.startswith(">"):
            out.append(" " * len(line))
        else:
            out.append(line)
    return "\n".join(out)


def promise_search(text: str) -> re.Match[str] | None:
    """PROMISE_WITHOUT_WATCH_RE over the reply with quotes and code blanked."""
    return PROMISE_WITHOUT_WATCH_RE.search(_mask_quotes_and_code(text))


PROMISE_FALLBACK_LINE = "추가 확인은 재요청 필요."


def cut_untagged_promise(body: str) -> str:
    """Cuts the reply at its first untagged promise and appends the fallback.

    Used both when the rewrite still promises and when the rewrite run
    itself failed or came back silent. The cut position
    comes from the masked text, whose offsets equal the original's, so a
    quoted example above the promise survives. No promise leaves the body
    untouched.
    """
    cut = promise_search(body or "")
    if not cut:
        return body
    trimmed = body[: cut.start()].rstrip()
    return f"{trimmed}\n\n{PROMISE_FALLBACK_LINE}" if trimmed else PROMISE_FALLBACK_LINE


def promise_without_watch_prompt(body: str, offer_continue: bool = False) -> str:
    """Rewrite prompt asking the model to either add the [[WATCH: ...]] tag
    or drop the follow-up promise entirely; with `offer_continue` a third way
    is to keep work left undone by tagging it `[[CONTINUE]]`.
    """
    choices = "셋" if offer_continue else "둘"
    third = (
        "3. 지켜볼 대상이 아니라 이 턴에서 끝내지 못한 일이 남아 있고 그것을 이어서 하겠다는 말이면, "
        "같은 내용에 맨 끝 줄로 [[CONTINUE]] 만 붙인다. 이 줄이 있으면 같은 스레드에서 이어서 진행하는 "
        "턴이 자동으로 등록된다.\n"
    ) if offer_continue else ""
    return (
        "방금 낸 답에 지켜보다가 결과가 나오면 보고하겠다는 취지의 말이 있는데, "
        "맨 끝에 [[WATCH: ...]] 태그가 없다.\n"
        "이 태그가 없으면 감시 큐에 등록되지 않아 실제로는 아무도 다시 보지 않는다.\n\n"
        f"방금 쓴 답 :\n{body}\n\n"
        f"아래 {choices} 중 하나로 다시 쓴다.\n"
        "1. 지금 실행이 끝난 뒤에도 확인할 대상이 실제로 있으면, 같은 내용에 "
        "맨 끝 줄로 [[WATCH: 확인할 대상을 구체적으로. dag_id, run_id, task_id 등 "
        "나중에 이 문장 하나만 보고 다시 조회할 수 있을 만큼 값을 담은 한국어 문장]] "
        "을 붙인다.\n"
        "2. 지켜볼 대상이 없으면 지켜보겠다, 끝나면 보고하겠다는 말 자체를 빼고, "
        "지금까지 한 조치와 지금 상태만 남기고 끝낸다. 다시 물어봐 달라는 권유 문장을 "
        "붙이지 않는다. 문장 종결 형식은 방금 쓴 답의 것을 그대로 따른다.\n"
        f"{third}"
        "내용을 새로 지어내지 않는다. 방금 쓴 것을 이 규칙에 맞춰 다시 담는다."
    )


# A watch check turn runs read-only (tool_list_for(readonly=True)): it can
# read files, logs and Slack, but cannot run ps, send a test request or call
# anything that acts, so such a registration is stopped here.
WATCH_NEEDS_ACTION_RE = re.compile(
    r"(\bps\b|pgrep|프로세스\s*목록|\[테스트\]|테스트\s*(요청|메시지|질문)"
    r"|요청을?\s*(보내|넣|날려)|(직접|실제로?)\s*(요청|실행|호출|보내)"
    r"|실행해\s*(보|서)|돌려\s*(보|서))"
)


def watch_needs_action_prompt(body: str, desc: str) -> str:
    return (
        f"{WATCH_ACTION_LEAD}\n"
        f"감시 문장 : {desc}\n\n"
        "감시 확인 턴은 읽기 전용이라 ps, 테스트 요청 보내기, 명령 실행을 하지 못한다. "
        "그대로 등록하면 확인 턴은 그 항목을 미완료로 남기고 사람에게 넘긴다.\n\n"
        f"방금 쓴 답 :\n{body}\n\n"
        "아래 둘 중 하나로 다시 쓴다.\n"
        "1. 이 턴에 실행할 수 있으면 지금 실행하고 결과를 답에 쓴다. 그 항목은 WATCH 에서 뺀다.\n"
        "2. 이 턴이 끝난 뒤에만 생기는 결과면, 읽기만으로 판정할 증거로 감시 문장을 바꾼다. "
        "예 : worker.pid 와 state.json started_at 이 어느 시각 이후인지, worker 로그에 "
        "특정 문구가 찍혔는지, 슬랙 스레드에 어떤 답이 올라왔는지."
    )


class WatchPromiseGuard(OutputGuard):
    """Extracts the [[WATCH:]] target for registration, and requests a
    rewrite when a follow-up promise has no tag.

    Actually registering the watch job and calling the engine again are the
    caller's job; this only returns the target via `detail["watch_desc"]`
    or a `rerun` request. With `offer_continue` (auto_resume on) a promise
    backed by a `[[CONTINUE]]` line is left alone: that tag queues the follow-up.
    Only for a turn that can queue one (`GuardContext.can_continue`): on any other the tag
    would leave the promise with nothing behind it.
    """

    name: ClassVar[str] = "watch_promise"

    def __init__(self, offer_continue: bool = False) -> None:
        self._offer_continue = offer_continue

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        m = search_tail_tag(WATCH_RE, body or "")
        if m and _NOWATCH_LINE_RE.search(m.group("trailing") or ""):
            # An explicit NOWATCH in the same closing marker block wins: drop
            # the WATCH line, register nothing.
            log.warning("감시 표식과 NOWATCH 가 함께 있어 감시를 등록하지 않는다 : %s", m.group("desc")[:120])
            stripped = (body[: m.start()] + (m.group("trailing") or "")).rstrip()
            return GuardResult(body=stripped, changed=True, detail={"watch_conflict": m.group("desc").strip()})
        if m:
            desc = m.group("desc").strip()
            due = m.group("due") or ""
            if WATCH_NEEDS_ACTION_RE.search(desc):
                if not ctx.is_rewrite_retry:
                    return GuardResult(
                        body=body,
                        changed=False,
                        detail={"watch_needs_action": desc},
                        rerun=RerunRequest(
                            reason="watch_needs_action",
                            rewrite_prompt=watch_needs_action_prompt(body, desc),
                            guard_name=self.name,
                        ),
                    )
                log.warning("실행이 필요한 감시가 재작성 뒤에도 남아 그대로 등록한다 : %s", desc)
            stripped = (body[: m.start()] + (m.group("trailing") or "")).rstrip()
            return GuardResult(
                body=stripped, changed=True, detail={"watch_desc": desc, "watch_due": due},
            )

        cut = promise_search(body or "")
        offer_continue = self._offer_continue and ctx.can_continue
        if not cut or (offer_continue and has_signal_line(CONTINUE_RE, body or "")):
            return GuardResult(body=body, changed=False)

        if ctx.is_rewrite_retry:
            return GuardResult(
                body=cut_untagged_promise(body),
                changed=True,
                detail={"promise_without_watch_retry_failed": True},
            )

        return GuardResult(
            body=body,
            changed=False,
            detail={"promise_without_watch": True},
            rerun=RerunRequest(
                reason="promise_without_watch",
                rewrite_prompt=promise_without_watch_prompt(body, offer_continue),
                guard_name=self.name,
            ),
        )
