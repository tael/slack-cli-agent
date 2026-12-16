#!/usr/bin/env python3
"""Helper for the block-kit skill: validate, preview link, template lookup.

  python3 bk.py validate <file|->      validate with blocks.validate
  python3 bk.py preview  <file|->      print a Block Kit Builder preview link
  python3 bk.py check    <file|->      both of the above
  python3 bk.py templates [key]        list templates, or print one with its link

Input is a message payload `{"blocks": [...]}`, a bare block array, or a view
`{"view": {...}}`. `-` reads stdin. blocks.validate needs no authentication.
"""

from __future__ import annotations

import json
import pathlib
import sys
import urllib.parse
import urllib.request

BUILDER = "https://app.slack.com/block-kit-builder/#"
VALIDATE_URL = "https://slack.com/api/blocks.validate"
TEMPLATES = pathlib.Path(__file__).resolve().parent.parent / "assets/templates.json"


def load(source: str) -> dict:
    raw = sys.stdin.read() if source == "-" else pathlib.Path(source).read_text("utf-8")
    data = json.loads(raw)
    if isinstance(data, list):
        return {"blocks": data}
    return data


def builder_url(payload: dict) -> str:
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return BUILDER + urllib.parse.quote(compact, safe="")


def validate(payload: dict) -> int:
    # blocks.validate takes exactly one of blocks, view, message, as a
    # form-urlencoded body whose values are JSON strings. A JSON body reads no
    # parameter and returns invalid_arguments.
    if "view" in payload:
        field, value = "view", payload["view"]
    elif "blocks" in payload:
        field, value = "blocks", payload["blocks"]
    else:
        print("blocks 도 view 도 없다. 페이로드 형태를 확인한다.")
        return 2

    form = urllib.parse.urlencode(
        {field: json.dumps(value, ensure_ascii=False)}
    ).encode("utf-8")
    req = urllib.request.Request(
        VALIDATE_URL,
        data=form,
        # A charset suffix returns a superfluous_charset warning.
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    if result.get("ok"):
        print("검증 통과")
    else:
        print("검증 실패 : " + str(result.get("error")))
        print(json.dumps(result, ensure_ascii=False, indent=2))

    # blocks.validate does not flag a missing top-level text, which
    # notifications and screen readers show instead of the blocks.
    if "blocks" in payload and not payload.get("text"):
        print("경고 : 최상위 text 가 없다. 알림 문구가 비어 나간다.")

    return 0 if result.get("ok") else 1


def show_templates(key: str | None) -> int:
    if not TEMPLATES.exists():
        print(f"템플릿 파일이 없다 : {TEMPLATES}")
        return 2
    templates = json.loads(TEMPLATES.read_text("utf-8"))
    if key is None:
        for k, tpl in templates.items():
            print(f"{k}  [{tpl['surface']}]  {tpl['title']}")
        return 0
    matches = [k for k in templates if k.startswith(key)]
    if not matches:
        print(f"그런 템플릿이 없다 : {key}")
        return 2
    for k in matches:
        tpl = templates[k]
        print(f"## {k} {tpl['title']}")
        print(f"- 표면 : {tpl['surface']}")
        print(f"- 주의 : {tpl['note']}")
        print(f"- 미리보기 : {builder_url(tpl['payload'])}")
        print(json.dumps(tpl["payload"], ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "templates":
        return show_templates(argv[2] if len(argv) > 2 else None)
    if len(argv) < 3:
        print(__doc__)
        return 2
    payload = load(argv[2])
    if cmd == "preview":
        print(builder_url(payload))
        return 0
    if cmd == "validate":
        return validate(payload)
    if cmd == "check":
        code = validate(payload)
        print(builder_url(payload))
        return code
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
