"""A mention gets the files other people posted earlier in its thread."""

from __future__ import annotations

from pipeline_builders import build_pipeline, make_ctx, ok_response
from slack_sdk.errors import SlackApiError

from slack_cli_agent.slack.attachments import AttachmentStore, DownloadResult
from slack_cli_agent.slack.thread_files import ThreadFiles


class RepliesClient:
    def __init__(self, messages, error=None) -> None:
        self._messages = messages
        self._error = error

    def conversations_replies(self, **kwargs):
        if self._error:
            raise self._error
        return {"messages": self._messages}


def _file(name: str, mimetype: str = "text/plain") -> dict:
    return {"name": name, "mimetype": mimetype, "size": 3, "url_private_download": f"https://files/{name}"}


def _thread_files(tmp_path, client) -> tuple[ThreadFiles, list[str]]:
    fetched: list[str] = []

    def download(url: str, token: str) -> DownloadResult:
        fetched.append(url)
        return DownloadResult("text/plain", b"abc")

    store = AttachmentStore(tmp_path / "attach", lambda: "token", download)
    return ThreadFiles(client, store, lambda m: m.get("user") == "U_BOT", max_pages=3), fetched


def test_file_in_an_earlier_reply_is_downloaded_once(tmp_path) -> None:
    client = RepliesClient([
        {"ts": "1.0", "user": "U1", "text": "review"},
        {"ts": "2.0", "user": "U_BOT", "files": [_file("mine.txt")]},
        {"ts": "3.0", "user": "U2", "files": [_file("digest.txt"), _file("voice.m4a", "audio/mp4")]},
        {"ts": "4.0", "user": "U1", "text": "<@U_BOT> read it"},
        {"ts": "5.0", "user": "U2", "files": [_file("later.txt")]},
    ])
    files, fetched = _thread_files(tmp_path, client)

    found = files.before("C1", "1.0", "4.0")
    again = files.before("C1", "1.0", "4.0")

    assert [f["name"] for f in found] == ["digest.txt"]
    assert found[0]["from_thread"] is True
    assert [f["local_path"] for f in again] == [found[0]["local_path"]]
    assert fetched == ["https://files/digest.txt"]


def test_unreadable_thread_gives_no_files(tmp_path) -> None:
    client = RepliesClient([], SlackApiError("no", {"error": "missing_scope"}))
    files, _ = _thread_files(tmp_path, client)

    assert files.before("C1", "1.0", "4.0") == ()


def test_failed_download_leaves_only_that_file_out(tmp_path) -> None:
    client = RepliesClient([
        {"ts": "2.0", "user": "U2", "files": [_file("broken.txt")]},
        {"ts": "3.0", "user": "U2", "files": [_file("digest.txt")]},
    ])

    def download(url: str, token: str) -> DownloadResult:
        if url.endswith("broken.txt"):
            raise OSError("connection reset")
        return DownloadResult("text/plain", b"abc")

    store = AttachmentStore(tmp_path / "attach", lambda: "token", download)
    files = ThreadFiles(client, store, lambda m: False, max_pages=3)

    assert [f["name"] for f in files.before("C1", "1.0", "4.0")] == ["digest.txt"]


def test_turn_is_told_about_a_thread_file(tmp_path) -> None:
    path = tmp_path / "3.0" / "digest.txt"
    entry = {"name": "digest.txt", "mimetype": "text/plain", "local_path": str(path), "from_thread": True}
    pipeline, parts = build_pipeline(responses=[ok_response()], thread_files=lambda *_: (entry,))

    pipeline.handle(make_ctx(ts="4.0", thread_ts="1.0"))

    assert parts["composer"].contexts[0].files == (entry,)
