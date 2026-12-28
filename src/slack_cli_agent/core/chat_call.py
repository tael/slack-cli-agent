"""Which owner messages one tool-less call may answer, and what that call is told.

The call both sorts and answers: it returns HANDOFF for anything that needs work, and the message
then takes the usual path with nothing posted.
"""

from __future__ import annotations

import re

from ..guard.short_call import is_call_only
from .auto_resume import is_synthetic_request
from .context import RequestContext, is_continuation
from .fast_ack import strip_mentions
from .greeting import HANDOFF, CallProfile

MAX_CHARS = 120
#: The end of the conversation shown to the call.
HISTORY_CHARS = 5000

RULES = f"""# 이번 턴

도구, 파일, 웹, 실행 수단이 없는 빠른 답 호출이다. 먼저 아래 둘 중 하나를 고른다.

1. 넘김 : 답 전체를 `{HANDOFF}` 한 단어로만 쓴다. 아래 중 하나라도 맞으면 넘긴다
- 조회, 확인, 검색, 계산 실행, 파일·설정·코드 변경, 작성·발송, 예약, 재시도가 필요하다
- 승인, 선택, 진행 지시, 완료 통보, 앞 작업의 조건 변경이다 ("응", "1번", "해봐", "했어", "그걸로 해")
- 작업 상태, 일정, 시세, 날씨, 이 봇의 설정·동작·속도·원인처럼 확인해야 맞는 사실을 묻거나 지적한다
- 링크나 첨부가 있거나, 답에 필요한 사실이나 가리키는 대상이 지난 대화에 없다
- 판단이 서지 않는다

2. 바로 답 : 지난 대화나 널리 알려진 상식만으로 끝나는 질문, 의견, 감상, 말뜻 확인에만 쓴다
- 1~3문장으로 답한다. 제목, 표, 멘션, 이모지, 대괄호 표식을 쓰지 않는다
- 확인한 일, 시각, 작업 상태, 남은 일의 유무를 말하지 않고 작업을 약속하지 않는다"""

CHAT = CallProfile(
    model="sonnet", effort="low", rules=RULES, timeout_sec=6.0, max_prompt_bytes=8000, max_reply_chars=900,
)

#: Requests and approvals. A miss only costs one short call; a hit skips it.
_WORK = re.compile(
    r"해\s?(?:줘|주세요|줄래|봐|라|놔|둬)|하(?:세요|자|시오|십시오)|할\s?것|바랍니다|부탁|확인|조회|찾아|검색|고쳐|수정|만들"
    r"|올려|보내|등록|예약|진행|실행|머지|배포|요약|정리|알려|체크|리뷰|계속|승인|취소|삭제|추가|바꿔|변경|재시도|다시|멘션|설정|말투|그만|중단|멈춰"
    r"|://|```",
)
_APPROVAL = re.compile(
    r"(?:응|어|엉|네|넵|예|ㅇㅇ|ㅇㅋ|ㄱㄱ|ㄴㄴ|아니|아니오|아니요|오케이|ok|okay|yes|no|go|좋아|좋아요|그래|그래요|해|했어|됐어|완료|\d+번?)+",
    re.IGNORECASE,
)


def is_chat_message(ctx: RequestContext) -> bool:
    """A person's short addressed message with nothing attached and no word that asks for work."""
    text = strip_mentions(ctx.text)
    bare = "".join(c for c in text if c.isalnum())
    return (
        bool(bare) and len(text) <= MAX_CHARS and not (ctx.from_bot or ctx.unaddressed)
        and not (ctx.files or ctx.missed_files or ctx.unfurl_attachments)
        and not is_synthetic_request(ctx) and not is_continuation(ctx) and not is_call_only(ctx.text, ())
        and not _WORK.search(text) and not _APPROVAL.fullmatch(bare)
    )
