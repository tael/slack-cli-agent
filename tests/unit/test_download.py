"""HttpDownloader unit tests. No real network; a fake is injected as `opener`."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Self

import pytest

from slack_cli_agent.slack.attachments import AttachmentStore
from slack_cli_agent.slack.download import HttpDownloader


class _FakeResponse:

    def __init__(self, data: bytes, headers: dict[str, str] | None = None) -> None:
        self._data = data
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _RecordingOpener:

    def __init__(self, response: _FakeResponse | None = None, error: Exception | None = None) -> None:
        self._response = response
        self._error = error
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: Any, timeout: float | None = None) -> _FakeResponse:
        self.calls.append({"request": request, "timeout": timeout})
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response


def test_token_attached_to_auth_header() -> None:
    opener = _RecordingOpener(_FakeResponse(b"data"))
    downloader = HttpDownloader(token_provider=lambda: "xoxb-token1", opener=opener)

    downloader("https://slack/files/x")

    request = opener.calls[0]["request"]
    assert request.get_header("Authorization") == "Bearer xoxb-token1"


def test_gets_token_again_on_every_call() -> None:
    tokens = iter(["old-token", "new-token"])
    opener = _RecordingOpener(_FakeResponse(b"data"))
    downloader = HttpDownloader(token_provider=lambda: next(tokens), opener=opener)

    downloader("https://slack/files/x")
    downloader("https://slack/files/x")

    first, second = opener.calls
    assert first["request"].get_header("Authorization") == "Bearer old-token"
    assert second["request"].get_header("Authorization") == "Bearer new-token"


def test_body_bytes_are_included_as_is() -> None:
    opener = _RecordingOpener(_FakeResponse(b"binarydata"))
    downloader = HttpDownloader(token_provider=lambda: "t", opener=opener)

    result = downloader("https://slack/files/x")

    assert result.data == b"binarydata"


def test_content_type_included() -> None:
    opener = _RecordingOpener(_FakeResponse(b"x", headers={"Content-Type": "image/png"}))
    downloader = HttpDownloader(token_provider=lambda: "t", opener=opener)

    result = downloader("https://slack/files/x")

    assert result.content_type == "image/png"


def test_content_type_with_parameters_keeps_only_front_piece() -> None:
    opener = _RecordingOpener(_FakeResponse(b"x", headers={"Content-Type": "text/html; charset=utf-8"}))
    downloader = HttpDownloader(token_provider=lambda: "t", opener=opener)

    result = downloader("https://slack/files/x")

    assert result.content_type == "text/html"


def test_a_content_type_with_mixed_uppercase_is_normalized_to_lowercase() -> None:
    opener = _RecordingOpener(_FakeResponse(b"x", headers={"Content-Type": "IMAGE/PNG"}))
    downloader = HttpDownloader(token_provider=lambda: "t", opener=opener)

    result = downloader("https://slack/files/x")

    assert result.content_type == "image/png"


def test_empty_string_without_content_type_header() -> None:
    opener = _RecordingOpener(_FakeResponse(b"x", headers={}))
    downloader = HttpDownloader(token_provider=lambda: "t", opener=opener)

    result = downloader("https://slack/files/x")

    assert result.content_type == ""


def test_timeout_is_passed_to_the_opener() -> None:
    opener = _RecordingOpener(_FakeResponse(b"x"))
    downloader = HttpDownloader(token_provider=lambda: "t", opener=opener, timeout=5.0)

    downloader("https://slack/files/x")

    assert opener.calls[0]["timeout"] == 5.0


def test_default_timeout_is_30_seconds() -> None:
    opener = _RecordingOpener(_FakeResponse(b"x"))
    downloader = HttpDownloader(token_provider=lambda: "t", opener=opener)

    downloader("https://slack/files/x")

    assert opener.calls[0]["timeout"] == 30.0


def test_a_send_exception_propagates_as_is() -> None:
    opener = _RecordingOpener(error=ConnectionError("network broken"))
    downloader = HttpDownloader(token_provider=lambda: "t", opener=opener)

    with pytest.raises(ConnectionError):
        downloader("https://slack/files/x")


def test_exception_message_has_no_token() -> None:
    opener = _RecordingOpener(error=ConnectionError("network broken"))
    downloader = HttpDownloader(token_provider=lambda: "super-secret-token", opener=opener)

    with pytest.raises(ConnectionError) as exc_info:
        downloader("https://slack/files/x")

    assert "super-secret-token" not in str(exc_info.value)


def test_attachment_store_actually_saves_file(tmp_path: Path) -> None:
    """Wire HttpDownloader into AttachmentStore.downloader and check it stores.

    AttachmentStore.downloader takes (url, token), but HttpDownloader gets its own
    token through token_provider, so wrap it in a thin adapter that passes only the
    url, as the real wiring does.
    """
    opener = _RecordingOpener(_FakeResponse(b"pngdata", headers={"Content-Type": "image/png"}))
    downloader = HttpDownloader(token_provider=lambda: "xoxb-token", opener=opener)

    store = AttachmentStore(
        attach_dir=tmp_path / "attach",
        token_provider=lambda: "xoxb-token",
        downloader=lambda url, token: downloader(url),
    )
    event = {
        "ts": "1700000000.0",
        "files": [{"name": "photo.png", "url_private_download": "https://slack/x", "size": 10}],
    }

    saved = store.save(event)

    assert len(saved) == 1
    assert Path(saved[0].path).read_bytes() == b"pngdata"
