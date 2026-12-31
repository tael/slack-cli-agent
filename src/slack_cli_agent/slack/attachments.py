"""Downloads and stores message attachments.

The downloader is injected so unit tests never hit the network. A
download can come back 200 with an HTML login page when the token
lacks access, so Content-Type is checked instead of trusting the
status code.
"""

from __future__ import annotations

import logging
import mimetypes
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .permalinks import parse_slack_links

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DownloadResult:
    content_type: str
    data: bytes


@dataclass(frozen=True)
class SavedAttachment:
    path: str
    name: str
    kind: str
    # Position in the event's files; names can repeat within one message.
    index: int


Downloader = Callable[[str, str], DownloadResult]

_NAME_MAX_BYTES = 255


def _fit_name(name: str, prefix: str = "") -> str:
    """Returns `prefix + name`, shortening the stem so it fits the filesystem's byte limit.

    The extension is kept; only the stem loses trailing characters.
    """
    budget = _NAME_MAX_BYTES - len(prefix.encode())
    if len(name.encode()) <= budget:
        return prefix + name
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or len(ext.encode()) + 1 > budget // 2:
        stem, ext = name, ""
    else:
        ext = dot + ext
    room = budget - len(ext.encode())
    while len(stem.encode()) > room:
        stem = stem[:-1]
    return prefix + stem + ext


class AttachmentStore:
    def __init__(
        self,
        attach_dir: Path,
        token_provider: Callable[[], str],
        downloader: Downloader,
        max_files: int = 5,
        max_bytes: int = 20 * 1024 * 1024,
        keep_hours: int = 48,
    ) -> None:
        self._attach_dir = attach_dir
        self._token_provider = token_provider
        self._downloader = downloader
        self._max_files = max_files
        self._max_bytes = max_bytes
        self._keep_hours = keep_hours

    def save(self, event: Mapping[str, Any]) -> list[SavedAttachment]:
        files = event.get("files") or []
        if not files:
            return []
        token = self._token_provider()
        if not token:
            return []

        saved: list[SavedAttachment] = []
        used: set[str] = set()
        where = self._attach_dir / str(event.get("ts") or "misc")
        for index, f in enumerate(files[: self._max_files]):
            url = f.get("url_private_download") or f.get("url_private")
            if not url:
                continue
            size = f.get("size") or 0
            if size > self._max_bytes:
                continue
            name = re.sub(r"[^\w.\-가-힣]+", "_", f.get("name") or f.get("id") or "file")
            # The sanitizer never emits '+', so a renamed copy cannot hit another file's name.
            # The default macOS filesystem ignores case and Unicode normalization, so Image.png
            # and image.png, or NFC and NFD spellings of one name, would be stored as one file.
            name = _fit_name(name)
            key = unicodedata.normalize("NFC", name).casefold()
            if key in used:
                name = _fit_name(name, f"{index}+")
                key = unicodedata.normalize("NFC", name).casefold()
            dest = where / name
            used.add(key)
            try:
                result = self._downloader(url, token)
            except Exception:  # noqa: BLE001 - one attachment failing shouldn't block the rest
                log.warning("첨부 다운로드 실패 : %s", name)
                continue
            if "text/html" in (result.content_type or ""):
                # Slack returns a login page (still HTTP 200) when we lack access to the file.
                continue
            if len(result.data) > self._max_bytes:
                continue
            try:
                where.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(result.data)
            except OSError:
                # One file's write failure must not abort the whole channel.
                log.warning("첨부 저장 실패 : %s", name)
                continue
            saved.append(
                SavedAttachment(
                    # Absolute regardless of how attach_dir was configured --
                    # the engine subprocess's cwd is workdir, not this process's.
                    path=str(dest.resolve()),
                    name=f.get("name") or name,
                    kind=f.get("mimetype") or result.content_type,
                    index=index,
                )
            )
        return saved

    def download(self, event: Mapping[str, Any]) -> tuple[tuple[dict[str, Any], ...], int]:
        """Downloads an event's files and merges the local path back onto
        Slack's own file fields, so callers keep whatever shape Slack sent
        plus `local_path`/`mimetype`."""
        saved = self.save(event)
        requested = len(event.get("files") or ())
        # Missed count travels even when nothing was saved: a prompt section
        # reads it to tell the model a file was attached but not seen.
        missed = max(0, requested - len(saved))
        if not saved:
            return (), missed
        originals = event.get("files") or []
        merged: list[dict[str, Any]] = []
        for item in saved:
            original = dict(originals[item.index])
            original["name"] = item.name
            original["mimetype"] = item.kind
            original["local_path"] = item.path
            merged.append(original)
        return tuple(merged), missed

    def thread_root_files(self, event: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
        """Files already saved from the thread's first message, for a reply in that thread.

        A reply such as "what was in that seminar?" carries no file itself, while the
        photo it asks about sits on the thread's first message.
        Audio is left out so a clip is not transcribed again on every reply."""
        thread_ts = str(event.get("thread_ts") or "")
        ts = str(event.get("ts") or "")
        if not thread_ts or thread_ts == ts or "/" in thread_ts or thread_ts.startswith("."):
            return ()
        where = self._attach_dir / thread_ts
        try:
            paths = sorted(p for p in where.iterdir() if p.is_file())
        except OSError:
            return ()
        found: list[dict[str, Any]] = []
        for p in paths[: self._max_files]:
            kind = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            if kind.startswith("audio/"):
                continue
            found.append(
                {"name": p.name, "mimetype": kind, "local_path": str(p.resolve()), "from_thread": True}
            )
        return tuple(found)

    def earlier_files(self, message: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Files of an earlier message in the thread, downloaded unless already saved.

        Audio is left out for the same reason as in thread_root_files."""
        ts = str(message.get("ts") or "")
        wanted = [
            f for f in message.get("files") or ()
            if not str(f.get("mimetype") or "").startswith("audio/")
        ]
        if not wanted:
            return []
        saved = [
            dict(f) for f in self.thread_root_files({"ts": "", "thread_ts": ts})
        ]
        if len(saved) >= min(len(wanted), self._max_files):
            return saved
        files, _ = self.download({"ts": ts, "files": wanted})
        return [{**f, "from_thread": True} for f in files]

    def cleanup(self, now: float | None = None) -> int:
        cut = (now if now is not None else time.time()) - self._keep_hours * 3600
        removed = 0
        try:
            for p in self._attach_dir.glob("*/*"):
                if p.is_file() and p.stat().st_mtime < cut:
                    p.unlink()
                    removed += 1
            for d in self._attach_dir.glob("*"):
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
        except OSError as exc:
            # Swallowing silently would make "never able to delete, due to permissions" look healthy.
            log.warning("첨부 정리 실패 : %s", exc)
        return removed


# # Slack's `attachments` field is used for two entirely different things.
# # 1. When a person pastes a link, Slack "unfurls" that message into a preview.
# #    It has `is_msg_unfurl` or `from_url`, and its `text`/`fallback` is the body
# #    of the message the link points to.
# # 2. Alert apps (Grafana etc.) leave the top-level `text` empty and carry the whole
# #    body in the attachments' pretext/title/text/fields.
# # Mixing the two would put the link-preview label on an alert body, hence two functions.


def is_unfurl_attachment(attachment: Mapping[str, Any]) -> bool:
    """Whether this is a preview Slack unfurled itself from a pasted link.

    Alert-app attachments carry neither marker.
    """
    return bool(attachment.get("is_msg_unfurl") or attachment.get("from_url"))


def unfurled_messages(
    attachments: Iterable[Mapping[str, Any]] | None, limit: int = 2000
) -> tuple[dict[str, Any], ...]:
    """Recovers the body of the message a link-preview attachment points to.

    Even for a link into an unreadable channel, the pasting person's message already
    carries the body Slack unfurled.
    """
    out: list[dict[str, Any]] = []
    for a in attachments or ():
        if not is_unfurl_attachment(a):
            continue
        body = a.get("text") or a.get("fallback") or ""
        if not body:
            continue
        out.append({
            "author": a.get("author_subname") or a.get("author_name") or "",
            "ts": a.get("ts") or "",
            "from_url": a.get("from_url") or "",
            "text": body[:limit],
        })
    return tuple(out)


def attachment_body_texts(
    attachments: Iterable[Mapping[str, Any]] | None, limit: int = 12000
) -> tuple[str, ...]:
    """Recovers the body from an alert-style (non-unfurl) attachment.

    Alert apps leave the top-level text empty and carry the whole body here.
    """
    out: list[str] = []
    for a in attachments or ():
        if is_unfurl_attachment(a):
            continue
        parts = [a.get("pretext"), a.get("title"), a.get("text")]
        parts += [f"{f.get('title', '')}: {f.get('value', '')}" for f in a.get("fields") or ()]
        body = "\n".join(p for p in parts if p) or a.get("fallback") or ""
        if body:
            out.append(body[:limit])
    return tuple(out)


def file_metadata(files: Iterable[Mapping[str, Any]] | None) -> tuple[dict[str, Any], ...]:
    """Keeps only the minimum that tells a file is attached.

    Content is not fetched here. Dropping the fact that files exist would make a body
    with no text read as having no content.
    """
    return tuple(
        {"id": f.get("id"), "name": f.get("name"), "mimetype": f.get("mimetype")}
        for f in files or ()
    )


def unfurl_matches(attachment: Mapping[str, Any], channel: str, thread_ts: str) -> bool:
    """Whether this unfurl attachment is for exactly this link (channel+thread_ts).

    Matched against the permalink in `from_url`. `parse_slack_links` applies the same
    rules once more instead of comparing strings, so notation differences such as the
    presence of thread_ts in the query string do not matter.
    """
    if not is_unfurl_attachment(attachment):
        return False
    found = parse_slack_links(attachment.get("from_url"))
    return bool(found) and found[0].channel == channel and found[0].thread_ts == thread_ts
