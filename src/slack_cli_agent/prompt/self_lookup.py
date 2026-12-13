"""What to run instead of reading the virtualenv when the bot looks up its own code.

The vendor path guard denies reads under the venv; this is the line the
self-config section adds after its "do not walk the venv" sentence, so the
model has the replacement commands before the guard has to deny anything.
"""

from __future__ import annotations

VENV_LOOKUP_NOTE = (
    ". 대신 설치 출처는 python -c 'import slack_cli_agent; print(slack_cli_agent.__file__)', "
    "설치 버전은 importlib.metadata.version, 떠 있는 커밋은 boot.json 의 head 로 본다"
)
