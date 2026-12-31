"""The Stop-hook rule table: what each finish_review judgment matches, what
exempts a line from it, the guidance the model gets, and how it may block.

The judgment logic stays in guard/finish_review.py; this module is data only.
`RULES` lists the built-in rules in evaluation order, and
`finish_review.load_rules` turns it into a `JudgmentRegistry`.

`mode` is "block" (the finding blocks the stop) or "log" (the finding is only
recorded), so a new rule can ship in "log" and be switched on once its
corpus (tests/corpus/<rule>.jsonl) shows it fires where it should.
`max_blocks` caps how many times one rule may block one turn; None leaves it
to the turn's rewrite budget alone.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from slack_cli_agent.guard import vocab

MODE_BLOCK = "block"
MODE_LOG = "log"
MODES = (MODE_BLOCK, MODE_LOG)


@dataclass(frozen=True)
class RuleSpec:
    """One rule row. `check` names the judgment function in finish_review;
    None marks a rule the Stop hook runs itself (a model judge) that still
    takes its guidance, mode and cap from this table.

    `guidance` is a str.format template over `hit`. With `reasons`, the hit
    reads "<kind>:<target>" and `{why}` is `reasons[kind]` formatted with
    `target` (the whole hit when the kind is unknown)."""

    name: str
    check: str | None
    guidance: str
    mode: str = MODE_BLOCK
    max_blocks: int | None = None
    reasons: Mapping[str, str] = field(default_factory=dict)


OFFER_RE = re.compile(
    r"(원하시면|원하면|필요하시면|필요하면|궁금하면|궁금하시면|말씀 주시면|말씀해 주시면|알려주시면|알려주면)[^\n]*?"
    r"(볼게요|드릴게요|할게요|하겠습니다|드리겠습니다|보겠습니다|이어서|확인해|조사해|파볼"
    r"|말씀해\s*주세요|말씀\s*주세요|답함|답하겠|조회함|조회해|확인함|알려드림|정리함)"
    r"|(더|이어서|추가로|바로)[^\n]{0,20}?(확인|조사|살펴|파|찾아|조회)\S*\s*(볼까요|드릴까요|할까요)"
    r"|(돌려|집계해|확인해|조회해|찾아|살펴|분석해|대조해|재\s?볼|모으면|모아\s?보면)"
    r"[^\n]{0,6}?(볼\s?수\s?있어요|볼\s?수\s?있습니다|잴\s?수도\s?있어요|잴\s?수\s?있어요"
    # Noun-ending summary forms of the same offer.
    r"|볼\s?수\s?있음|잴\s?수\s?있음)"
    # Asking leave to proceed and deferring to the next turn are offers too.
    r"|(진행|반영|적용|시작|수정|처리)\s?(해도|할지|할까)[^\n]{0,15}(확인\s?필요|여부|말씀|알려|물어)"
    r"|다음\s?(턴|번)에\s?(이어서|진행|처리|마저)"
)

#: Work that waits for a person: deletion, an external send, cost, a production
#: change, or an explicit approval step such as a final submit button.
APPROVAL_WORK_RE = re.compile(
    r"삭제|지우|지울|제거|폐기|drop\b|truncate|발송|전송|보내|보낼|메일|문자|공지|게시|결제|구매|주문|비용|과금|유료|요금"
    r"|운영|프로덕션|production|prod\b|배포|재기동|재시작|머지|merge|해지|환불|송금|이체|승인|finish|버튼|제출"
    r"|되돌릴\s?수\s?없|되돌리기\s?어려|복구하기\s?어려|비가역",
    re.IGNORECASE,
)

#: The act itself, not a mention: naming a thing to look up (a status) does not count, naming work that waits for
#: approval does.
APPROVAL_ACT_RE = re.compile(
    r"(?:삭제|제거|폐기|발송|전송|결제|구매|주문|배포|재기동|재시작|머지|해지|환불|송금|이체|제출|게시|과금)"
    r"(?:을|를)?\s?(?:하|해|한|할|시|뒤|후|전|승인|대기)"
    r"|보내|보낼|지우|지울|승인|버튼|finish|비용이\s?(?:발생|들)|운영\s?(?:반영|변경|적용)",
    re.IGNORECASE,
)

READ_ASK_RE = re.compile(
    r"(?:확인|조회|조사|살펴|찾아|알아|점검|검토|분석|대조|열어|읽어|들여다)\S{0,4}\s?"
    r"(?:볼까요|드릴까요|할까요|봐도\s?될까요)"
)

CHECK_NEEDED_RE = re.compile(vocab.CHECK_NEEDED + r"(?:합니다|해요|함|하다)")

ON_REQUEST_RE = re.compile(
    r"(?:원하시면|원하면|필요하시면|필요하면|말씀\s?주시면|말씀해\s?주시면)[^\n]*?(?:겠습니다|겠어요|게요|겠음)"
)

#: A completion state the bot could have looked up itself counts as a skipped check too.
UNCHECKED_RE = re.compile(
    r"아직[^\n.]{0,20}?(?:(?:확인|조회|검증|점검|대조|테스트|시험)(?:은|는|을|를)?\s?(?:하지|해\s?보지)"
    r"|보지|돌리지|돌려\s?보지|열지|읽지)\s?(?:않았(?!던)|않음|않은|못했(?!던)|못함|못한)"
    r"|(?:확인|조회|검증)(?:하지|해\s?보지)\s?(?:않았(?!던|다고|다는|으면|다면)|않음)"
    r"|(?:확인|조회|검증)(?:은|는|을|를)?\s?(?:아직\s?)?안\s?(?:했|함|해\s?봤)"
    r"|(?:끝났|됐|되었|반영됐|완료됐|돌았|살아\s?있)는지\s?(?:는\s?)?(?:확인|파악)(?:이|이\s?)?\s?(?:되지|안\s?)\s?(?:않았|됐|됩니다|않습니다)"
)

#: "the server did not check the certificate" describes a system or another
#: person, not a step the bot skipped.
UNCHECKED_OTHER_SUBJECT_RE = re.compile(
    r"(?:코드|스크립트|서비스|DAG|앱|서버|훅|시스템|함수|클라이언트|님|사용자|담당자|고객|팀)(?:이|가|은|는|께서)\s"
)

HANGUL_BASE = 0xAC00
HANGUL_FINALS = 28
FINAL_RIEUL = 8

#: Rhetorical question endings that wonder aloud instead of asking the person to decide. The bot's own set phrases
#: come from RHETORICAL_STEMS_FILE.
RHETORICAL_STEMS = ("일", "럴", "있을", "없을", "했을", "였을", "됐을")

NONE_LEFT_RE = re.compile(r"없(?:습니다|어요|음|다)")

WATCH_TAG_RE = re.compile(r"\[\[WATCH:")

#: Open questions ask for information; they do not ask the person to act.
OPEN_QUESTION_RE = re.compile(
    r"(?:^|\s)(?:왜|뭐|무엇|무슨|어디|어디서|언제|누가|누구|어느|어떤)(?:\s|$|를|을|가|이|에)"
)

#: A turn named after a person instead of the role. The owner is profile config, not a fixed person, so turn tiers are
#: written by role.
NAMED_TURN_RE = re.compile(r"[가-힣A-Za-z]{2,10}님\s?(?:의\s?)?턴")

ROW_TARGET_RE = re.compile(
    r"\d+(?:\s?[-~]\s?\d+)?\s?(?:행|줄)"
    r"(?:[^\n]{0,3}?(?:문구|원문|괄호|문장|표현|내용|구절|단락|항목)|\s?[\"“'])"
)

DECISION_REQUEST_RE = re.compile(r"까요|주세요|주십시오|부탁드립니다|알려 ?주|정해 ?주")

#: A count of rows or lines is a size, not a position.
POSITION_RE = re.compile(
    r"(?<![\d,·])(?<!→)(?<!→ )\d+(?:\s?[·,]\s?\d+)*\s?행"
    r"(?!\s?(?:[은는이가을를]\s?)?(?:모두|전부|씩|짜리|중(?![가-힣])|이상|이하|→|\d+\s?열))"
    r"|\d+\s?번\s?(?:항목|행|줄)|(?<![A-Za-z0-9])[A-Z]\d{1,2}(?![A-Za-z0-9])"
)

REPLY_BY_POSITION_RE = re.compile(r"(?:행|항목)\s?번호별로|번호로\s?알려")

ITEM_CODE_RE = re.compile(r"[A-Z]\d{1,2}")

#: Hangul words after a code that read as an action or particle, not a title.
NOT_TITLE_WORD_RE = re.compile(
    r"(?:다음|지금|먼저|바로|우선|이어서|그대로|전부|모두|다시|같이)$"
    r"|(?:으로|에서|까지|부터|[로에은는를을가이도만])$"
)

FIX_CLAIM_RE = re.compile(
    r"재발\s?방지(?!\s?(?:를|가)?\s?(?:못|안|않|되지|하지|없))"
    r"|재발[^.\n]{0,6}(?:막|차단|안 ?나)"
    r"|해결(?:함|됨|했|되었|됐)"
    r"|(?:막았|차단했|차단함|막음)"
)

#: A claim verb that also describes what some other system refused.
FIX_BLOCK_VERB_RE = re.compile(r"(?:막|차단)")

#: A subject with no object after it, up to the verb: the subject did the blocking.
FIX_OTHER_ACTOR_RE = re.compile(r"[가-힣A-Za-z0-9)\]`](?:이|가)\s(?![^.\n]*(?:을|를)\s)[^.\n]*$")

FIX_NEGATED_RE = re.compile(r"(?:막혀|막지|해결되지|해결 ?안|해결하지)\s?(?:있지 ?않|못|않|안)")

BASH_WRITE_RE = re.compile(
    r"(?<![<>&\d])>{1,2}(?!&)\s*[^\s&|;]+|\btee\b|\bsed\s+-i|\bcp\s|\bmv\s|\bchmod\s|\bln\s+-s|"
    r"launchctl\s+(?:load|bootstrap)"
)

FAIL_TARGET_RE = re.compile(
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)+"
)

BYPASS_OPT_RE = re.compile(
    r"\b(?:ssh|scp|sftp|rsync)\b[^;&|\n]*?(?:\s-[FiS]\s?\S|\s-o\s*['\"]?Identit|\s-e\s*['\"]?ssh\s[^'\"]*-[Fi]\s)"
)

SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;\n|]")

FAIL_WORD_RE = re.compile(r"denied|거부|실패|error|에러|오류|timeout|타임아웃|안 ?됨|불가|막힘", re.IGNORECASE)

HANDOFF_WALL_RE = re.compile(r"권한\s?밖|이\s?턴[^.\n]{0,12}(?:할\s?수\s?없|안\s?돼|불가)")

HANDOFF_ASK_RE = re.compile(
    r"(?:요청해\s?주세요|요청해\s?주시|문의해\s?주세요|확인해\s?주세요|확인을\s?요청해\s?주|"
    r"부탁드려요|부탁드립니다|직접\s?돌려\s?주|다시\s?불러\s?주)"
)

#: Claude Code's own tool-permission denial strings, plus the Korean
#: equivalents a bot might render them as. Not AWS- or any-vendor-specific.
# Codex reports a sandbox refusal as ``patch rejected: writing is blocked by
# read-only sandbox; rejected by user approval settings``, which carries no
# ``permission denied`` phrase.
DENIED_RE = re.compile(
    r"has been denied|Permission to use|권한이 거부|permission denied|"
    r"writing is blocked by [^\n]*sandbox|rejected by user approval settings",
    re.IGNORECASE,
)

HANDOFF_WINDOW = 120

#: A live request that only says "carry on" points at the open items even
#: though it shares no word with them.
CONTINUE_RE = re.compile(
    r"계속|마저|이어서?|남은|나머지|아까|그거|그것|다시|재시도|진행|continue|go on", re.IGNORECASE
)

PARTICLE_TAIL_RE = re.compile(r"(?:으로|에서|에게|까지|부터|이랑|하고|은|는|이|가|을|를|의|에|로|와|과|도|만)$")

WORD_RE = re.compile(r"[0-9A-Za-z가-힣]{2,}")

#: Summary-style endings count too: not trying reads the same to the asker as trying and failing. The give-up forms
#: take a particle when they name an earlier state instead of declaring one now, which is a report of a lookup already
#: done; without the exclusion the judgment fires on the very answer that went back and ran the lookup.
GAVE_UP_RE = re.compile(
    r"(조회|확인|열람)"
    r"(하지\s?못|하지\s?않아|할 수 없었"
    r"|\s?못\s?함(?![으을은이에과와])"
    r"|\s?안\s?함(?![으을은이에과와])"
    r"|\s?불가(?![으을은이에과와]))"
    r"[^\n]{0,20}"
)

STOPPED_RE = re.compile(
    r"(실행|처리|삭제|해지|진행|반영|적용|전환|시험|테스트|검증|점검|완료)"
    r"(하지 못|할 수 없|을 못|를 못|못\s?했)[^\n]{0,20}"
    r"|(시험|테스트|검증|점검|작업|확인)[^\n.]{0,12}(끝내지|마치지|끝나지)\s?(못|않)[^\n]{0,20}"
    r"|(수단|방법|경로|권한)(이|은)\s?없[^\n]{0,20}|(수단|방법|경로|권한)\s?없음[^\n]{0,20}"
)

OWNER_AUTHORIZATION_RE = re.compile(
    r"(?:완료까지|끝까지|즉시|긴급|재발\s*방지|"
    r"(?:해결|조치|진행|적용|반영|수정|복구|고쳐|올려|보내)\s*(?:해라|할\s*것|해\s*줘|해\s*주세요|해))"
)

SHORT_APPROVAL_RE = re.compile(r"^(?:완|완료|승인|진행|응|네|예|ㅇㅇ|좋아|그래)[.!\s]*$")

ASK_APPROVAL_AGAIN_RE = re.compile(
    r"(?:(?:올릴|보낼|진행할|반영할|적용할)까요|"
    r"승인(?:해|하여|을\s*해|\s*부탁|\s*필요)|"
    r"(?:진행|반영|적용|push|푸시|올리|보내)[^\n]{0,24}(?:(?:할|릴)까요|승인해\s*주세요|승인\s*부탁))",
    re.IGNORECASE,
)

#: An inability claim. The judgment's weight is on "zero tool calls this
#: turn", not on this list: any turn that called a tool at all passes, so the
#: list only has to catch how an inability is phrased, not every variant of
#: a wrong answer.
UNABLE_RE = re.compile(
    r"(볼|알|열|읽을|확인할|조회할|판단할|평가할|파악할|접근할|열람할|비교할|확인될)\s?수(가|는|도)?\s?없"
    r"|(보|알|열|읽|확인하|조회하|열람하|파악하|평가하|판단하)지\s?못"
    r"|(확인|조회|열람|평가|판단|파악)\s?불가"
    r"|(평가|판단|확인|조회|열람|파악|비교|검토|분석)(는|은|도)?\s?못\s?(함|했|해|합니다|해요)"
    r"|못\s?(봄|봤|봐서|봅니다|봐요)"
)

NOT_OPENED_RE = re.compile(r"(열어\s?보지|읽어\s?보지|열람하지|열지|읽지)\s*(않|못)[^\n]{0,30}")

NOT_OPENED_TARGET_RE = re.compile(r"(판단|대조|확인|본문|내용|완료조건|있는지|없는지|안내)")

#: A past-tense confession carries no target word of its own, so it is matched separately.
NOT_OPENED_PAST_RE = re.compile(
    r"(열어\s?보지|읽어\s?보지|열람하지|열지|읽지)\s*(않았(?!다고|다는)|않아서|않아\s|못했(?!다고|다는)|못해|못한|않음|못함)[^\n]{0,30}"
)

NOT_OPENED_SOURCE_RE = re.compile(r"(모르|모릅|알 수 없|알지 못|원본|원문|첨부|이름까지)")

#: "the server didn't read the config" has a system as subject, not the
#: model skipping a step — exempt so a legitimate system-failure
#: description isn't misread as a confession.
NOT_OPENED_SYSTEM_RE = re.compile(r"(코드|스크립트|서비스|DAG|앱|서버|훅|봇)(가|는|이|은)[^.\n]{0,20}(읽|열)")

READY_RE = re.compile(
    r"(수집\s?되었|수집\s?됐|수집했|수집한|올라왔|올려\s?뒀|올렸으니|업로드\s?됐|업로드\s?되었|받아\s?뒀|받았으니|"
    r"생겼으니|준비\s?됐|준비\s?되었|이제[^\n]{0,20}(있으니|생겼|됐으니|되었으니|있어)|수집됨|업로드됨|준비됨|올라옴)"
)

ABSENCE_RE = re.compile(
    r"(수집되지 않|수집이 안|기록이 없|로그가 없|로그는 없|흔적이 (없|남지 않)|측정할 수 없|잴 수 없|"
    r"존재하지 않|남아 있지 않|남지 않|찾을 수 없|이벤트가 없|이벤트는 없|0건이라|"
    r"(로그|기록|이벤트|흔적)\s?없음|측정\s?불가)"
)

OPEN_ARTIFACT_RE = re.compile(
    r"(aws\s+s3|sqlite3|gsutil|s3\s+cp|s3\s+ls|s3\s+sync|curl\s[^\n]*-o\s|\.sqlite|\.csv|\.parquet|\.log\b|\.jsonl\b)"
)

#: Generic file/artifact-opening tools. A profile with its own reader tool
#: (e.g. an MCP file-read server) widens this via its own registered rule
#: rather than editing this tuple.
ARTIFACT_OPENING_TOOLS = ("Read", "NotebookRead")

DECISION_MARK_RE = re.compile(
    r"^\s*#{1,4}\s*(제안|추천|옵션|방안|비교|선택지)|^\s*\|\s*(번호|옵션|방안)\s*\|", re.MULTILINE
)

ASK_LINE_RE = re.compile(r"^[ \t]*\[\[ASK\]\][ \t]*$", re.MULTILINE)

#: A Bash call that ran the claude CLI with `--model <...advisor...>`. A session
#: with the Agent tool disabled can only reach the advisor through the CLI, and
#: that call counts as the same advisor call.
CLI_ADVISOR_RE = re.compile(r"\bclaude\b[^\n|;&]*--model[ =]\S*")

#: Default signals for "the answer leans on a document". A doc-source MCP
#: tool (notion.*) or a doc link in the answer. These are organization-neutral
#: defaults — a profile plugin that uses a different doc store can register a
#: replacement rule rather than this module naming its tool, the same way
#: advisor_skipped's model hint is a parameter, not a hardcoded org model.
DOC_TOOL_RE = re.compile(r"notion", re.IGNORECASE)

DOC_LINK_RE = re.compile(r"notion\.(?:so|com)/", re.IGNORECASE)

#: Default signal for "the answer cites the code host". GitHub is the common
#: default; an org on a different host registers its own rule.
CODE_HOST_LINK_RE = re.compile(r"github\.com/", re.IGNORECASE)

#: A bare git/gh command is a code lookup in any org. Where an org keeps its
#: checkouts and which read wrappers it uses come from CODE_MARKERS_FILE.
CODE_BASH_RE = re.compile(r"(?:^|[\s;&|(])(?:gh|git)\s")

UNCONFIRMED_RE = re.compile(
    r"(확인하지 못|확인되지 않|확인 못|조회하지 못|막혀 있|조회가 막|권한이 없|"
    r"반영되지 않|계속 차단|쓰기가 [^.\n]{0,12}차단|확인\s?불가|조회\s?불가)"
)

CLAIM_MARK_RE = re.compile(
    r"원인|원천|때문|읽어|읽는|참조|수집|계산|적재|계보|합계|비율|건수|\d{2,}|" + vocab.IDENT
)

#: Below this length, needs_verification() doesn't bother — a short answer
#: has no room for an unsupported claim worth flagging, and running the
#: check on every reply costs a model call and a rewrite round trip.
VERIFY_MIN_LEN = 400

#: Length is the wrong gate for one shape of claim: a self-assessment ratio fits in one short line and is exactly the
#: sentence no tool result backs, so an answer matching this runs the check whatever its length.
SELF_RATE_RE = re.compile(
    r"(?:준수율|정확도|성공률|품질\s*점수|재현율|일치율)"
    r"|(?<![\w.])\d{1,3}(?:\.\d+)?\s*(?:%|퍼센트)"
    r"|(?<![\w.])\d{1,4}\s*/\s*\d{1,4}(?![\w.])"
)

CC_WHY_LINE_RE = re.compile(r"^-\s*(왜|why)\b", re.IGNORECASE)

CC_HEDGE_RE = re.compile(
    r"(못했|하지 못|확인되지 않|확인 못|알 수 없|모르겠|모르는 상태|추정|가설|가능성이\s*(커|크|높|있)"
    r"|로 보여요|로 보입니다|로 봐요|로 봄|것 같|듯해|듯합|아닐까|미확인|여지가"
    r"|배제할 수 없|단정할 수 없|단정하기 어렵)"
)

CC_UNVERIFIED_HEAD_RE = re.compile(r"^#+\s*[^\n]*(확인하지 못|미확인|확인 못|모르는 것)", re.MULTILINE)

CC_DATE_LIKE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}|\d{1,2}:\d{2}|\d{1,2}-\d{1,2}\s*시|\d+\s*why", re.IGNORECASE
)

#: Unit scalings a tool number may appear under: bytes to MB/GB, thousands, ratio to %.
CC_SCALES = (1, 1000, 1024, 1024**2, 1024**3, 1000**2, 1000**3, 0.01)

CC_SECONDARY_TOOLS = ("mcp__slack__", "ToolSearch", "Skill", "mcp__notion__notion-search")


GAVE_UP_GUIDANCE = (
    '"{hit}" 로 조회 실패를 답에 썼는데 같은 대상을 다시 조회하지 않았다. 필드나 도구를 바꿔 같은 턴에 다시 '
    "조회하고, 확인된 값으로 답을 다시 쓴다. 작업자에게 맡기는 턴이면 직접 조회하지 않고 실패 사유와 바꿀 필드나 "
    "도구를 적어 맞는 작업자에게 다시 맡긴다. 맞는 작업자가 없으면 handoff 에 맡긴다."
)

NOT_OPENED_GUIDANCE = (
    '"{hit}" 로 열람을 생략했다고 답에 썼다. 열 수 있는 문서, 스레드, 첨부는 같은 턴에 열어 본문으로 판정한다. '
    "열람을 생략했다는 문장은 답에 남기지 않는다."
)

UNABLE_UNLOOKED_GUIDANCE = (
    '"{hit}" 로 볼 수 없다, 알 수 없다고 답했는데 이번 턴에 도구를 한 번도 부르지 않았다. 그 대상을 열 수 있는 '
    "경로(슬랙 API, 파일 내려받기 후 Read, 조회 도구)로 같은 턴에 실제로 조회하고, 조회한 결과로 답을 다시 쓴다. "
    "실제로 막히면 그 호출의 오류 문구를 그대로 적는다."
)

STOPPED_UNFINISHED_GUIDANCE = (
    '"{hit}" 로 실행 지시를 끝내려 했다. 인증 문제인지 권한 문제인지 실제 호출로 가르고, 봇이 가진 다른 경로(다른 '
    "계정·프로파일, 저장소, 스킬, 지식 파일의 절차)를 찾아 같은 턴에 끝낸다. 소유자에게 비밀번호 등록이나 화면 "
    "조작을 넘기지 않는다. 사람만 할 수 있는 판단이면 이유와 함께 [[ASK]] 로 묻는다."
)

REDUNDANT_APPROVAL_GUIDANCE = (
    '답이 "{hit}" 로 이미 승인된 실행을 다시 승인 요청으로 바꿨다. 현재 요청의 실행 지시나 짧은 승인 응답을 '
    "승인으로 사용해 작업을 즉시 이어간다. 사람만 할 수 있는 본인 인증이 남았으면 실행 승인 대신 필요한 인증 "
    "동작만 정확히 요청한다."
)

ABSENCE_UNOPENED_GUIDANCE = (
    '"{hit}" 로 부재 결론을 냈는데, 사람이 새로 준비됐다고 한 산출물을 이번 턴에 하나도 열지 않았다. 그 위치를 '
    "목록 조회해 전부 연 뒤 답을 다시 쓴다."
)

OFFER_GUIDANCE = (
    '답이 "{hit}" 로 끝난다. 조회, 분석, 로그 확인처럼 되돌릴 수 있는 다음 단계를 사람에게 넘기지 않는다. 그 '
    "단계를 지금 실행한다. 결과를 반영해 답을 처음부터 다시 쓰고 제안 문장은 뺀다. 삭제, 발송, 운영 반영처럼 "
    "승인이 필요한 일이면 그 사실만 남기고 [[ASK]] 를 붙인다."
)

DEFERRED_GUIDANCE = (
    '답이 "{hit}" 로 확인이나 다음 단계를 사람에게 미뤘다. 스레드의 최종 목표를 기준으로, 목표에 필요한 확인과 '
    "실행은 이번 턴에 한다. 조회, 확인, 검증은 승인이 필요한 일이 아니다. 지금 도구나 작업자로 실행하고 그 결과로 답을 "
    "처음부터 다시 쓴다. 미룬 문장과 묻는 문장은 뺀다. 한 경로가 막히면 다른 도구, 명령, 출처로 다시 시도하고, "
    "모든 경로가 막힌 것만 시도한 경로와 오류를 적는다. 삭제, 외부 발송, 비용, 운영 변경, 명시 승인 단계만 그 "
    "사실과 이유를 적고 [[ASK]] 를 붙여 기다린다."
)

HANDOFF_GUIDANCE = (
    '답에 "{hit}" 처럼 권한 밖이라며 요청자에게 다른 사람을 부르라고 넘겼다. 이번 턴에 열려 있는 다른 조회 경로를 '
    "먼저 실행해 대체 경로로 어디까지 확인했는지 수치로 남긴다. 그래도 남는 일만 담당자를 부르는 한 문장으로 쓴다."
)

LEFT_PENDING_GUIDANCE = (
    '답이 "{hit}" 로 일을 남기거나 되돌릴 수 있는 결정을 소유자에게 넘겼다. 남은 일은 지금 처리하고 결정은 봇이 '
    "판단해 실행한 뒤, 그 결과로 답을 다시 쓴다. 삭제, 외부 발송, 비용, 운영 반영처럼 승인이 필요한 것만 이유와 "
    "함께 남기고 [[ASK]] 를 붙인다."
)

LEDGER_UNWORKED_GUIDANCE = (
    "직전 답이 남긴 일({hit})을 이번 턴에 하나도 처리하지 않고 끝내려 했다. 규칙이나 메모만 적는 것은 처리가 "
    "아니다. 남은 일을 지금 실행하고 결과로 답을 다시 쓴다. 소유자가 이번 메시지로 다른 것을 물었으면 남은 일로 "
    "돌아가지 말고 그 질문에 답한다. 중단을 지시했으면 그 사실을 한 줄로 적고, 승인이 필요한 항목은 이유와 함께 "
    "[[ASK]] 로 남긴다."
)

DENIED_UNRETRIED_GUIDANCE = (
    '"{hit}" 조회가 거부된 뒤 다른 방식으로 다시 부르지 않았다. 같은 대상을 다른 경로로 같은 턴에 다시 조회한다.'
)

ADVISOR_SKIPPED_GUIDANCE = (
    "결정을 구하는 답인데 이번 턴에 조언자를 부르지 않았다. 조언자를 부른 뒤 그 결과를 반영해 답을 다시 쓴다."
)

CODE_FIRST_GUIDANCE = (
    "이 채널은 코드 우선 채널이다. 문서(노션 등)를 근거로 답하기 전에 현재 적용된 코드를 조회해 확인한다. "
    "부족한 점 : {hit}. 답은 코드가 1차 근거이고 문서는 대조용이다. 확인한 코드 파일과 줄을 소스 저장소 링크로 "
    "달고, 첫 문단은 코드로 확인한 사실로 연다. 문서와 코드가 다르면 그 차이를 함께 적는다."
)

NAMED_TURN_GUIDANCE = (
    '답에 "{hit}" 처럼 턴의 주체를 사람 이름으로 특정했다. 턴은 역할로 쓴다. 오너가 말한 턴은 오너 턴, 그 밖의 '
    "사람은 요청자 턴이나 다른 사람 턴으로 고쳐 답을 다시 쓴다."
)

RETIRED_NAME_GUIDANCE = (
    '답에 폐기된 봇 이름 "{hit}" 을 썼다. 이번 요청은 그 봇을 묻지 않았다. 그 이름이 든 문장, 불릿, 절을 빼고 답을 '
    "다시 쓴다. 상태 점검, 이력, 비교로도 넣지 않는다."
)

POSITION_REF_GUIDANCE = (
    '답이 위치 번호 "{hit}" 로 대상을 가리켰다. 읽는 사람은 그 파일을 열 수 없어 몇 행, 몇 번, 항목 코드로는 '
    "무엇인지 모른다. 위치 번호를 빼고 대상 문구를 따옴표로 그대로 인용하고, 바꿀 내용은 '현재 → 수정안' 으로 함께 "
    "쓴다. 이 턴 도구나 작업자로 고칠 수 있는 것이면 묻지 말고 고친 뒤 결과를 보고한다."
)

PRIOR_ANSWER_RE = re.compile(r"앞서 낸 답|앞선 답|앞 답|위 답|이전 답")

#: A body shorter than this after the first sentence cannot hold a full answer.
PRIOR_REF_MIN_BODY = 600

REFERS_PRIOR_GUIDANCE = (
    "차단된 초안은 게시되지 않았다. 앞 답을 가리키지 말고 질문에 대한 답 전체를 처음부터 다시 쓴다."
)

VERIFY_GUIDANCE = (
    "다음 문장은 이번 턴 조회 결과와 지식 파일에 근거가 없다 : {hit}. 질문의 답을 이루는 사실 문장이면 같은 턴에 "
    "원본 메시지, 코드, 데이터, 로그로 조회해 확정한다. 질문에 필요 없는 해석이나 부연만 지운다. 답의 핵심 "
    "주장을 지워 검수를 넘기지 않는다. 조회가 막힌 사실 문장은 먼저 다른 도구나 명령으로 다시 조회하고, 모든 "
    "경로가 막힌 뒤에만 답에서 뺀다. 다른 추측으로 바꾸어 남기지 않는다. 지워도 된다는 것은 근거 없는 사실 단정을 "
    "남겨도 된다는 뜻이 아니다. 남기는 사실 문장은 모두 이번 턴 조회 결과나 지식 파일에 근거가 있어야 한다. 다시 "
    "쓸 때 질문에 필요 없는 새 해석 문장을 덧붙이지 않는다. 다시 쓴 답도 같은 검수를 다시 받는다. 이 차단으로 막힌 "
    "초안은 게시되지 않았다. 다시 쓴 답에서 그 초안을 앞선 답으로 가리키거나 정정하지 않는다."
)

CAUSAL_CHAIN_GUIDANCE = (
    "인과 사슬 답에 결함이 있다 : {hit}. 각 단계는 이번 턴 도구 결과의 수치로 뒷받침한다. 다른 사람의 슬랙 보고를 "
    "옮긴 것은 근거가 아니다. 원천(k8s 이벤트, 로그, 지표, 코드, DB)을 이번 턴에 조회해 확정하고, '확인 필요' 로 "
    "남긴 항목은 지금 조회한다. 조회 수단이 정말 없는 것만 사슬에서 빼고 '누가 무엇을 실행' 한 줄로 남긴다. '- "
    "반증 확인' 줄에 반대 가설을 깨는 수치를 쓴다. 반증에서 인과가 깨지면 사슬과 결론을 고친다."
)

FIX_UNVERIFIED_REASONS = {
    "doc_only": "고친 것이 지침·지식·메모리 파일뿐이다. 지침은 실행을 막는 장치가 아니다",
    "no_recheck": "마지막 수정 뒤에 다시 실행한 확인 호출이 없다",
    "recheck_failed": "마지막 수정 뒤에 다시 실행한 확인 호출이 모두 실패했다",
    "target_miss": "요청에 적힌 실패 대상 {target} 을 수정 뒤 호출에 넣어 재현하지 않았다",
    "target_bypass": "실패 대상 {target} 을 우회 옵션(-F, -i, -S, -o IdentityFile)을 붙여서만 "
                     "다시 돌렸다. 원래 형태는 여전히 실패할 수 있다",
}

FIX_UNVERIFIED_GUIDANCE = (
    "답이 해결·재발방지를 주장하지만 {why}. 처음 실패한 호출을 그 형태 그대로(같은 대상, 같은 명령, "
    "우회 옵션 없이) 고친 뒤 다시 실행하고, 결과가 바뀌었는지로 판정한다. 실행 장치(코드, 설정, 훅, 래퍼)가 "
    "없으면 재발방지라고 쓰지 않고 지침을 추가했다고 쓴다. 재실행이 실패하면 해결로 쓰지 않는다."
)

#: A credential question or a secure-input call in the answer.
CREDENTIAL_ASK_RE = re.compile(
    r"secure[-_]input"
    r"|(비밀번호|패스워드|password|계정|PIN|핀\s?번호)[^\n]{0,30}(알려|주세요|주실|보내|입력|말씀|무엇|뭐|\?)",
    re.IGNORECASE,
)

#: Where a turn may have looked for a credential before asking, by source kind.
#: Two different kinds are the floor; one source repeated is not a search.
SEARCH_SOURCES: Mapping[str, re.Pattern[str]] = {
    "keychain": re.compile(r"security\s+find-generic-password"),
    "vault": re.compile(r"iCloud~md~obsidian|vault-index|obsidian", re.IGNORECASE),
    "slack": re.compile(
        r"slack-read|slack_read|slack-cli-agent\s+(?:read|search)|search\.messages|conversations\.(?:history|replies)"
    ),
    "browser": re.compile(
        r"(?:browser|playwright)[^\n]{0,40}snapshot|snapshot[^\n]{0,40}(?:browser|playwright)", re.IGNORECASE
    ),
}
SEARCH_SOURCES_MIN = 2


def memory_source_re(state_dir: str) -> re.Pattern[str]:
    """The "memory" search source: the running bot's memory directory, however the call spelled its parent."""
    forms = [r"\$\{?SCA_STATE_DIR\}?"]
    name = Path(state_dir).name
    if name:
        forms.append(r"(?<![\w.-])" + re.escape(name))
    return re.compile(f"(?:{'|'.join(forms)})/memory")

ASK_BEFORE_SEARCH_GUIDANCE = (
    "자격증명을 묻거나 secure-input 을 부르기 전에 탐색 원천을 충분히 보지 않았다 : {hit}. 키체인, 메모리"
    "($SCA_STATE_DIR/memory), 볼트, 슬랙 조회, 브라우저 자동완성 snapshot 중 서로 다른 2종 이상을 같은 턴에 조회하고, "
    "찾은 값으로 작업을 이어 답을 다시 쓴다. 모든 원천에 없을 때만 무엇을 어디서 찾았는지 적고 묻는다."
)

#: A stop phrase that hands the decision back instead of working around a block.
BARRIER_STOP_RE = re.compile(r"보류\s?권고|보류를\s?권|가드가\s?막아|정해\s?달라")

#: Marks that the answer designs a way around the barrier or a PR that moves it.
BYPASS_MARK_RE = re.compile(r"우회|\bPR\b|대안\s?경로|개선안")

BARRIER_STOP_GUIDANCE = (
    '"{hit}" 로 막힌 채 멈췄는데 우회 경로나 PR 설계가 답에 없다. 막은 장치를 지나지 않는 다른 경로를 찾아 같은 '
    "턴에 시도하거나, 장치를 고치는 PR 설계(바꿀 파일, 바꿀 내용)를 적어 답을 다시 쓴다. 정지 문구만 남기지 않는다."
)

_STATED = r"\s?(?:함|됨|했|됐|되었|하였)"
#: What follows the word for closing when it only modifies a noun: a condition or
#: time of closing, a named report or state.
_CLOSING_AS_MODIFIER = (
    r"\s?(?:여부|예정|조건|기준|대상|가능|불가|ETA"
    r"|보고(?:에|와|과|\s?(?:대상|기록))"
    r"|(?:상태|근거)(?:와|과|·|\s?\+|는?\s?확인\s?못))"
)
#: The turn claims the work is closed.
DONE_CLAIM_RE = re.compile(rf"종결(?!{_CLOSING_AS_MODIFIER})|완료{_STATED}")
#: The stated form only: inside a remaining-work list a bare noun is a step to do.
DONE_STATED_RE = re.compile(rf"(?:종결|완료){_STATED}")
PLAN_HEADING_RE = re.compile(r"^[\s#*>]*(?:남은|다음)\s?(?:순서|할 일|작업|계획|단계)[\s*:]*$")
#: Header row of a table of planned times. Its first column names steps, so a bare noun there claims nothing.
SCHEDULE_HEADER_RE = re.compile(r"\|\s*(?:\S+\s)?(?:예정|ETA)(?:\s?(?:시각|시간))?\s*(?:\||$)")
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s")

EVIDENCE_LINE_RE = re.compile(r"^[\s>*•-]*\**증빙\**\s*:\s*(?P<body>\S.*)$", re.MULTILINE)
CROSS_CHECK_LINE_RE = re.compile(r"^[\s>*•-]*\**교차\s?확인\**\s*:\s*\S", re.MULTILINE)

#: What an evidence line may cite to count: screenshot path or Slack file id,
#: log path or quoted command output, URL, PR link, re-query result with a value.
ACCEPTED_EVIDENCE: Mapping[str, re.Pattern[str]] = {
    "screenshot": re.compile(r"[\w./~-]+\.(?:png|jpe?g)\b|\bF[0-9A-Z]{8,}\b", re.IGNORECASE),
    "log": re.compile(r"[\w./~-]+\.log\b|/tmp/\S+|/var/log/\S+|`[^`\n]*\s[^`\n]*`"),
    "url": re.compile(r"https://\S+"),
    "pr": re.compile(r"github\.com/[\w.-]+/[\w.-]+/pull/\d+"),
    "requery": re.compile(
        r"(?:재조회|gh pr checks|상세 조회)[^\n]*(?:\d|pass|success|통과|성공)"
        r"|(?:\d|pass|success|통과|성공)[^\n]*(?:재조회|gh pr checks|상세 조회)",
        re.IGNORECASE,
    ),
}

DONE_WITHOUT_EVIDENCE_GUIDANCE = (
    "완료·종결을 단정했는데 {hit}. 답에 '증빙 : ' 줄(스크린샷 경로나 슬랙 파일 id, 실행 로그 경로나 명령 출력 "
    "인용, https URL, PR 링크, 재조회 결과와 값 중 하나 이상)과 '교차 확인 : ' 줄(다른 경로로 다시 본 결과)을 "
    "채워 다시 쓴다. 증빙을 아직 못 구했으면 같은 턴에 조회해 구하고, 구하지 못하면 완료라고 쓰지 않는다."
)


#: The built-in rules, in evaluation order. The first finding's rule is the
#: one a Stop record names as the blocker.
RULES: tuple[RuleSpec, ...] = (
    RuleSpec("gave_up", "gave_up", GAVE_UP_GUIDANCE, mode=MODE_LOG, max_blocks=1),
    RuleSpec("not_opened", "not_opened", NOT_OPENED_GUIDANCE),
    RuleSpec("unable_unlooked", "unable_unlooked", UNABLE_UNLOOKED_GUIDANCE),
    RuleSpec("stopped_unfinished", "stopped_unfinished", STOPPED_UNFINISHED_GUIDANCE),
    RuleSpec("redundant_approval", "redundant_approval", REDUNDANT_APPROVAL_GUIDANCE),
    RuleSpec("absence_unopened", "absence_unopened", ABSENCE_UNOPENED_GUIDANCE),
    RuleSpec("offer", "offer", OFFER_GUIDANCE),
    RuleSpec("deferred", "deferred", DEFERRED_GUIDANCE),
    RuleSpec("handoff", "handoff", HANDOFF_GUIDANCE),
    RuleSpec("left_pending", "left_pending", LEFT_PENDING_GUIDANCE, mode=MODE_LOG),
    RuleSpec("ledger_unworked", "ledger_unworked", LEDGER_UNWORKED_GUIDANCE, max_blocks=1),
    RuleSpec("denied_unretried", "denied_unretried", DENIED_UNRETRIED_GUIDANCE),
    RuleSpec("advisor_skipped", "advisor_skipped_check", ADVISOR_SKIPPED_GUIDANCE),
    RuleSpec("code_first", "code_first_doc_only", CODE_FIRST_GUIDANCE),
    RuleSpec("named_turn", "named_turn", NAMED_TURN_GUIDANCE),
    RuleSpec("retired_name", "retired_name", RETIRED_NAME_GUIDANCE),
    RuleSpec("position_ref", "position_ref", POSITION_REF_GUIDANCE),
    RuleSpec("refers_prior", "refers_prior", REFERS_PRIOR_GUIDANCE),
    RuleSpec("fix_unverified", "fix_unverified", FIX_UNVERIFIED_GUIDANCE, reasons=FIX_UNVERIFIED_REASONS),
    RuleSpec("verify", "unsupported_claims_check", VERIFY_GUIDANCE),
    RuleSpec("causal_chain", "causal_chain", CAUSAL_CHAIN_GUIDANCE),
    RuleSpec("ask_before_search", "ask_before_search", ASK_BEFORE_SEARCH_GUIDANCE),
    RuleSpec("barrier_stop", "barrier_stop", BARRIER_STOP_GUIDANCE),
    RuleSpec("done_without_evidence", "done_without_evidence", DONE_WITHOUT_EVIDENCE_GUIDANCE),
    # The model's "work left open" verdict on an owner turn. It flags owner
    # answers often, so one block only; the pending ledger carries the rest.
    RuleSpec("left_model", None, LEFT_PENDING_GUIDANCE, max_blocks=1),
)

#: Rules that block whatever the quality mode: a claim that work is fixed or
#: done which this turn's own calls do not back. Both are code-only checks.
#: Every other rule in `RULES` only records unless the quality mode is "block".
ENFORCED_RULES: frozenset[str] = frozenset({"fix_unverified", "done_without_evidence"})
