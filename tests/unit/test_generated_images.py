"""Code uploads an image Codex generated in this turn but did not post.

The model does not reliably call image_post_from_file itself, so the upload cannot depend on it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response
from slack_sdk.errors import SlackClientError

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.observability.audit import IncidentKind
from slack_cli_agent.slack.generated_images import (
    NOTICE_IMAGE_UPLOAD_FAILED,
    ImageUpload,
    SlackGeneratedImagePoster,
    new_generated_images,
)
from slack_cli_agent.slack.tool_post import SlackToolPostMerger


def _image(home: Path, thread_id: str, name: str, mtime: float) -> Path:
    d = home / "generated_images" / thread_id
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_bytes(b"png")
    os.utime(f, (mtime, mtime))
    return f


def codex(body: str, thread_id: str = "th-1", tools: list[str] | None = None,
          engine: str = "codex") -> EngineResponse:
    base = ok_response(body, thread_id)
    return EngineResponse(**{**base.__dict__, "engine": engine, "raw": {"tools": tools or []}})


class FakeClient:
    """files.completeUploadExternal returns before the share. files.info shows the
    thread share from the ``shared_after``-th call on; None means never shared.
    """

    def __init__(self, fail: bool = False, shared_after: int | None = 1,
                 share_ts: str = "1700000002.000200") -> None:
        self.fail = fail
        self.shared_after = shared_after
        self.share_ts = share_ts
        self.uploads: list[dict[str, Any]] = []
        self.info_calls = 0

    def files_upload_v2(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise SlackClientError("upload down")
        self.uploads.append(kwargs)
        return {"ok": True, "files": [{"id": "F1", "title": "x"}]}

    def files_info(self, file: str) -> dict[str, Any]:
        self.info_calls += 1
        shares: dict[str, Any] = {}
        if self.shared_after is not None and self.info_calls >= self.shared_after:
            up = self.uploads[-1]
            shares = {"public": {up["channel"]: [
                {"ts": self.share_ts, "thread_ts": up.get("thread_ts", "")},
            ]}}
        return {"ok": True, "file": {"id": file, "shares": shares}}


class FakeAudit:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def __call__(self, **kw: Any) -> None:
        self.records.append(kw)


class TestPickingNewImage:
    def test_only_pictures_made_after_this_turn_in_order_made(self, tmp_path: Path) -> None:
        _image(tmp_path, "th-1", "old.png", 100.0)
        b = _image(tmp_path, "th-1", "b.png", 300.0)
        a = _image(tmp_path, "th-1", "a.webp", 200.0)
        _image(tmp_path, "th-1", "note.txt", 250.0)
        assert new_generated_images(tmp_path, "th-1", 150.0) == [a, b]

    def test_empty_list_when_folder_is_missing(self, tmp_path: Path) -> None:
        assert new_generated_images(tmp_path, "th-x", 0.0) == []
        assert new_generated_images(tmp_path, "", 0.0) == []


def _poster(tmp_path: Path, client: FakeClient, audit: FakeAudit,
            sleeps: list[float] | None = None) -> SlackGeneratedImagePoster:
    return SlackGeneratedImagePoster(
        client, image_home_for=lambda engine: tmp_path if engine == "codex" else None,
        audit=audit, sleep=(sleeps.append if sleeps is not None else lambda _s: None),
    )


class TestPoster:
    def test_codex_turn_new_image_posted_to_thread(self, tmp_path: Path) -> None:
        f = _image(tmp_path, "th-1", "exec-1.png", 200.0)
        client, audit = FakeClient(), FakeAudit()
        poster = _poster(tmp_path, client, audit)
        images = poster.pending(150.0, [codex("x")])
        assert images == [f]
        assert poster.upload("C1", "1.0", images) == ImageUpload(ok=True, ts="1700000002.000200")
        up = client.uploads[0]
        assert up["channel"] == "C1" and up["thread_ts"] == "1.0"
        assert up["file_uploads"][0]["file"] == str(f)
        assert "initial_comment" not in up
        assert audit.records[0]["kind"] == IncidentKind.GENERATED_IMAGE_AUTOPOST.value

    def test_if_posting_tool_was_called_does_not_touch(self, tmp_path: Path) -> None:
        _image(tmp_path, "th-1", "exec-1.png", 200.0)
        client = FakeClient()
        resp = codex("x", tools=["mermaid.image_post_from_file"])
        assert _poster(tmp_path, client, FakeAudit()).pending(150.0, [resp]) == []

    def test_failed_post_tool_is_not_seen_as_posted(self, tmp_path: Path) -> None:
        _image(tmp_path, "th-1", "exec-1.png", 200.0)
        client = FakeClient()
        resp = EngineResponse(**{**codex("x").__dict__, "raw": {
            "tools": ["mermaid.image_post_from_file"],
            "tool_errors": ["mermaid.image_post_from_file : POST_CHANNEL 밖이다"],
        }})
        assert len(_poster(tmp_path, client, FakeAudit()).pending(150.0, [resp])) == 1

    def test_engine_other_than_codex_untouched(self, tmp_path: Path) -> None:
        _image(tmp_path, "th-1", "exec-1.png", 200.0)
        client = FakeClient()
        resp = codex("x", engine="claude")
        assert _poster(tmp_path, client, FakeAudit()).pending(150.0, [resp]) == []

    def test_upload_failure_gives_false_and_audit(self, tmp_path: Path) -> None:
        f = _image(tmp_path, "th-1", "exec-1.png", 200.0)
        audit = FakeAudit()
        assert _poster(tmp_path, FakeClient(fail=True), audit).upload("C1", "1.0", [f]).ok is False
        assert audit.records[0]["kind"] == IncidentKind.GENERATED_IMAGE_AUTOPOST_FAILED.value


class TestSharedWait:
    """Right after the completion response the file message is not in the thread yet.
    Wait until the share shows and return its ts so the answer lands in the same message.
    """

    def test_late_visible_share_waits_then_returns_ts(self, tmp_path: Path) -> None:
        f = _image(tmp_path, "th-1", "exec-1.png", 200.0)
        client = FakeClient(shared_after=3)
        sleeps: list[float] = []
        res = _poster(tmp_path, client, FakeAudit(), sleeps).upload("C1", "1.0", [f])
        assert res == ImageUpload(ok=True, ts="1700000002.000200")
        assert client.info_calls == 3 and len(sleeps) == 2

    def test_succeeds_without_ts_if_there_is_no_share_after_all(self, tmp_path: Path) -> None:
        f = _image(tmp_path, "th-1", "exec-1.png", 200.0)
        client = FakeClient(shared_after=None)
        res = _poster(tmp_path, client, FakeAudit()).upload("C1", "1.0", [f])
        assert res == ImageUpload(ok=True, ts=None)
        assert client.info_calls == 10

    def test_does_not_pick_a_share_from_another_thread(self, tmp_path: Path) -> None:
        f = _image(tmp_path, "th-1", "exec-1.png", 200.0)

        class Elsewhere(FakeClient):
            def files_info(self, file: str) -> dict[str, Any]:
                self.info_calls += 1
                return {"file": {"shares": {"public": {"C1": [{"ts": "9.9", "thread_ts": "8.8"}]}}}}

        client = Elsewhere()
        res = SlackGeneratedImagePoster(
            client, image_home_for=lambda _e: tmp_path, sleep=lambda _s: None, share_wait_tries=2,
        ).upload("C1", "1.0", [f])
        assert res == ImageUpload(ok=True, ts=None)


class FakePoster:
    def __init__(self, images: list[Path], ok: bool = True) -> None:
        self.images = images
        self.ok = ok
        self.pending_calls: list[tuple] = []
        self.uploads: list[tuple] = []

    def pending(self, since, responses):
        self.pending_calls.append((since, list(responses)))
        return list(self.images)

    def upload(self, channel, thread_ts, images, *, queued=False):
        self.uploads.append((channel, thread_ts, list(images)))
        return ImageUpload(ok=self.ok, ts="1700000002.000200" if self.ok else None)


class empty_thread_client:

    def __init__(self) -> None:
        self.replies_calls = 0

    def conversations_replies(self, **_kw: Any) -> dict[str, Any]:
        self.replies_calls += 1
        return {"messages": [{"ts": "1700000001.000100", "text": "질문"}]}


def _merger(updates: list[tuple]) -> tuple[SlackToolPostMerger, empty_thread_client]:
    client = empty_thread_client()
    merger = SlackToolPostMerger(
        client, is_self=lambda _m: True,
        update=lambda channel, ts, body, rich: updates.append((channel, ts, body)),
    )
    return merger, client


class TestPipeline:
    def test_response_after_posting_goes_via_usual_path(self) -> None:
        poster = FakePoster([Path("/x/a.png")])
        pipeline, parts = build_pipeline(responses=[codex("방 이미지예요")], generated_images=poster)
        pipeline.handle(make_ctx(channel="C1", thread_ts="1700000001.000100"))
        assert poster.uploads == [("C1", "1700000001.000100", [Path("/x/a.png")])]
        assert parts["publisher"].posted[-1]["text"] == "방 이미지예요"

    def test_answer_enters_uploaded_image_message_even_if_not_yet_in_thread(self) -> None:
        updates: list[tuple] = []
        merger, client = _merger(updates)
        poster = FakePoster([Path("/x/a.png")])
        pipeline, parts = build_pipeline(responses=[codex("방 이미지예요")],
                                         generated_images=poster, tool_post_merger=merger)
        outcome = pipeline.handle(make_ctx(channel="C1", thread_ts="1700000001.000100"))
        assert parts["publisher"].posted == []
        assert updates == [("C1", "1700000002.000200", "방 이미지예요")]
        assert outcome.posted_ts == "1700000002.000200"
        assert client.replies_calls == 1
        rec = parts["audit"].records[0]
        assert rec["answer_ts"] == "1700000002.000200"
        assert rec["answer_parts"] == ["1700000002.000200"]

    def test_unknown_shared_ts_reads_thread_and_merges(self) -> None:
        class TsUnknown(FakePoster):
            def upload(self, channel, thread_ts, images, *, queued=False):
                super().upload(channel, thread_ts, images)
                return ImageUpload(ok=True, ts=None)

        updates: list[tuple] = []
        merger, client = _merger(updates)
        pipeline, parts = build_pipeline(responses=[codex("답")],
                                         generated_images=TsUnknown([Path("/x/a.png")]),
                                         tool_post_merger=merger)
        pipeline.handle(make_ctx(channel="C1", thread_ts="1700000001.000100"))
        assert client.replies_calls == 1
        assert parts["publisher"].posted[-1]["text"] == "답"

    def test_silent_turn_also_posts_the_picture(self) -> None:
        poster = FakePoster([Path("/x/a.png")])
        pipeline, parts = build_pipeline(responses=[codex("[[침묵]]")], generated_images=poster)
        outcome = pipeline.handle(make_ctx(channel="C1", thread_ts="1700000001.000100"))
        assert outcome.silent is True
        assert poster.uploads == [("C1", "1700000001.000100", [Path("/x/a.png")])]
        assert parts["publisher"].posted == []

    def test_a_render_retrieval_rerun_upload_counts_as_a_post(self, tmp_path: Path) -> None:
        _image(tmp_path, "th-1", "exec-1.png", 2000.0)
        client = FakeClient()
        poster = _poster(tmp_path, client, FakeAudit())
        pipeline, _ = build_pipeline(
            responses=[
                codex("도식을 그렸습니다", tools=["mermaid.mermaid_render"]),
                codex("올렸습니다", tools=["mermaid.mermaid_render_and_post",
                                         "mermaid.image_post_from_file"]),
            ],
            generated_images=poster, now=lambda: 1000.0,
        )
        pipeline.handle(make_ctx())
        assert client.uploads == []

    def test_upload_failure_appends_the_fact_to_body(self) -> None:
        pipeline, parts = build_pipeline(responses=[codex("방 이미지예요")],
                                         generated_images=FakePoster([Path("/x/a.png")], ok=False))
        pipeline.handle(make_ctx())
        posted = parts["publisher"].posted[-1]["text"]
        assert posted.startswith("방 이미지예요")
        assert posted.endswith(NOTICE_IMAGE_UPLOAD_FAILED)

    def test_body_as_is_if_no_new_picture(self) -> None:
        poster = FakePoster([])
        pipeline, parts = build_pipeline(responses=[codex("답")], generated_images=poster)
        pipeline.handle(make_ctx())
        assert poster.uploads == []
        assert parts["publisher"].posted[-1]["text"] == "답"

    def test_if_the_question_was_erased_it_does_not_post(self) -> None:
        class Gone:
            def alive(self, channel, ts):
                return False

        poster = FakePoster([Path("/x/a.png")])
        pipeline, _ = build_pipeline(responses=[codex("답")], generated_images=poster,
                                     origin_alive=Gone())
        pipeline.handle(make_ctx())
        assert poster.uploads == []
