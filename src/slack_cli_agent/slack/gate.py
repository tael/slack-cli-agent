"""Decides whether to jump into a thread the bot wasn't addressed in,
and whether the bot's last message was left awaiting a reply.

The regexes are shaped to avoid backtracking blowup; see the comments
on REACTION_WORD for why no alternative there gets its own `+`.
"""

from __future__ import annotations

import re

from slack_cli_agent.core.markers import ELAPSED_LINE

# Matches the bot's own text ending in a question mark or a Korean
# question-ending suffix.
# # The question is often written in bold, so trailing emphasis marks are skipped too
ASKED_BACK = re.compile(r"(?:[?？]|까요|을까|ㄹ까|나요|린가요|드릴까)[\s.!*_~]*$")

# A plain-statement way of leaving a decision to the human, without a
# # question mark. A statement that defers to the person's reply isn't a question by
# # ASKED_BACK's pattern, so a short approval answering it is discarded as a reaction.
AWAITING_DECISION = re.compile(
    r"(?:말씀\s*(?:주시면|주세요|주시는\s*대로|부탁)"
    r"|알려\s*주(?:시면|세요)"
    r"|지시\s*(?:주시면|주세요|해\s*주세요)"
    r"|결정(?:해)?\s*주(?:시면|세요)"
    r"|(?:진행|반영|적용|실행|추가|삭제|정리)할지"
    r"|(?:확인|검토|판단|결정)\s*부탁)"
    r"[^\n]{0,40}$"
)

# Reaction words that don't expect a reply.
# No alternative here gets its own `+`. REACTION_ONLY wraps this whole
# group in `+` below, so an inner `+` would produce the form `(?:X+)+`,
# where the number of ways to split the same string doubles per character.
REACTION_WORD = (
    r"(?:오|와|우와|헐|아|어|음|흠|네|넵|예|응|good|굿|"
    r"감사(?:합니다|해요|요)?|고맙(?:습니다|다)|반가(?:워요|워|웠어요)|"
    r"좋(?:아요|아|네요|습니다|은데요?)|괜찮(?:아요|네요)|알겠(?:습니다|어요|어)|"
    r"확인(?:했습니다|했어요)?|그렇(?:군요|네요|구나|죠)|맞아요|역시|대박|짱|최고|"
    r"수고(?:하셨습니다|하셨어요|요)?|고생(?:하셨습니다|하셨어요)?|"
    r"ㅇㅇ|ㅋ|ㅎ|ㄱㅅ|굳)"
)
# Characters allowed between reaction words. The single-letter laughter
# alternatives REACTION_WORD already lists are deliberately left out:
# including them here would overlap that group and blow up backtracking.
REACTION_GAP = r"[\s.!~,]*"
REACTION_ONLY = re.compile(rf"^\s*(?:{REACTION_WORD}{REACTION_GAP})+$")
# Caps backtracking cost, not realistic input length. Longer input just
# skips the reaction check and falls through to answering.
REACTION_MAX_LEN = 120

# # A message entirely wrapped in one pair of parentheses, like an aside —
# a self-directed aside, not something addressed to the bot.
MUTTER_ONLY = re.compile(r"^[\(（].*[\)）]$", re.DOTALL)


class ResponseGate:
    def worth_answering(
        self, text: str, bot_asked: bool = False, has_files: bool = False
    ) -> bool:
        """Decide whether to jump into a thread the bot wasn't addressed in.

        Filters by vocabulary, not length — Korean commands are short (post, send,
        cancel). Anything that isn't purely reaction words gets forwarded to the model,
        including the judgment that this isn't a place to speak up.

        `has_files` overrides every filter below, including the empty-text
        and mutter-only checks: a screenshot or file can answer a question
        even when the body alone looks empty or reaction-only.
        """
        if has_files:
            return True
        t = (text or "").strip()
        if not t:
            return False
        # Filter this first: a muttered aside isn't an answer even if the bot just asked something.
        if MUTTER_ONLY.match(t):
            return False
        # A reply to the bot's own question counts no matter how short: the
        # shortest REACTION_WORD alternatives and a thumbs-up both approve.
        if bot_asked:
            return True
        if not re.search(r"[가-힣a-zA-Z0-9]", t):
            return False
        if len(t) <= REACTION_MAX_LEN and REACTION_ONLY.match(t):
            return False
        # # A closing pleasantry ("looking forward to working together") isn't a request even
        # # though it contains the word for "please", unless it's phrased as a question.
        return not (re.search(r"(?:잘|앞으로|많이)\s*부탁", t) and not re.search(r"[?？]", t))

    def asked_back(self, text: str) -> bool:
        """Whether the bot's last message was left awaiting a reply.

        Strips the timing footer first — otherwise a trailing short approval after a
        question is misread as a reaction because the footer sits between them.

        Checks both a question-ending suffix (ASKED_BACK) and the
        plain-statement approval request (AWAITING_DECISION) — either one
        means the last turn was waiting on a decision.
        """
        t = ELAPSED_LINE.sub("", (text or "").strip()).strip()
        return bool(ASKED_BACK.search(t) or AWAITING_DECISION.search(t))
