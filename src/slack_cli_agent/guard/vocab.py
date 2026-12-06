"""Word shapes the finish checks share, so two checks never disagree on what
counts as an identifier, a number or a check handed to someone else."""

from __future__ import annotations

import re

#: Dotted, dashed or underscored identifiers: bucket names, resource ARNs,
#: dag ids, module paths.
IDENT = r"[A-Za-z][A-Za-z0-9]*(?:[_.\-][A-Za-z0-9]+)+"
IDENT_RE = re.compile(IDENT)

#: The trailing group must end on a digit, not a comma: "48291," in
#: "건수는 48291, 원인은..." must not take the comma, or it stops matching the
#: same number's bare form elsewhere.
NUMBER_RE = re.compile(r"(?<![\w.])\d(?:[\d,]*\d)?(?:\.\d+)?")

CHECK_VERBS = "확인|조회|검증|점검|비교|대조|측정"
#: "확인 필요", "조회가 필요": a check named as still to be done.
CHECK_NEEDED = rf"(?:{CHECK_VERBS})(?:이|가)?\s?필요"
CHECK_NEEDED_RE = re.compile(CHECK_NEEDED)

#: A person or team named on the line: the check is theirs to do, not the bot's.
OTHER_OWNER_RE = re.compile(r"님|팀|담당")
