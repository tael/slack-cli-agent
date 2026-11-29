"""Link button message: an actions block whose button opens a URL."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

ACTION_LINK = "open_link"
MAX_LABEL = 75


def valid_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc) and len(url) <= 3000


def link_blocks(url: str, label: str) -> list[dict[str, Any]]:
    if not valid_url(url):
        raise ValueError("링크는 http 또는 https 주소여야 한다")
    text = (label or "링크 열기")[:MAX_LABEL]
    return [
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": ACTION_LINK,
                    "text": {"type": "plain_text", "text": text},
                    "style": "primary",
                    "url": url,
                }
            ],
        }
    ]


def post_link_button(
    client: Any, channel: str, thread_ts: str, url: str, label: str = ""
) -> str:
    """Posts the button message and returns its ts."""
    kwargs: dict[str, Any] = {
        "channel": channel,
        "text": f"{label or '링크 열기'} : {url}",
        "blocks": link_blocks(url, label),
        "unfurl_links": False,
    }
    if thread_ts:
        kwargs["thread_ts"] = thread_ts
    response = client.chat_postMessage(**kwargs)
    return str(response.get("ts") or "")
