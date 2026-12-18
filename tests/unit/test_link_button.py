import pytest

from slack_cli_agent.slack.link_button import link_blocks, post_link_button, valid_url


class FakeClient:
    def __init__(self):
        self.kwargs = None

    def chat_postMessage(self, **kwargs):
        self.kwargs = kwargs
        return {"ok": True, "ts": "1.2"}


def test_blocks_have_url_button():
    blocks = link_blocks("http://192.168.1.28:3100", "Langfuse 열기")
    button = blocks[0]["elements"][0]
    assert blocks[0]["type"] == "actions"
    assert button["url"] == "http://192.168.1.28:3100"
    assert button["text"]["text"] == "Langfuse 열기"


def test_rejects_non_http():
    assert not valid_url("javascript:alert(1)")
    with pytest.raises(ValueError):
        link_blocks("file:///etc/passwd", "x")


def test_post_in_thread_with_text_fallback():
    client = FakeClient()
    ts = post_link_button(client, "C1", "9.9", "https://a.example/x", "열기")
    assert ts == "1.2"
    assert client.kwargs is not None
    assert client.kwargs["thread_ts"] == "9.9"
    assert client.kwargs["text"] == "열기 : https://a.example/x"
