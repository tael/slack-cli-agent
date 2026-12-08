"""Readable directories reach the request.

readable_dirs was empty at the same spot as the allowed tool list. claude receives it
as --add-dir and codex and gemini as a system instruction sentence, so when empty,
persona and prompt files outside the working directory cannot be read.
"""

from __future__ import annotations

from pathlib import Path

from test_pipeline import build_pipeline, make_ctx, ok_response


def test_설정한_읽기_경로가_요청에_실린다() -> None:
    dirs = (Path("/tmp/읽기-가-고유"), Path("/tmp/읽기-나-고유"))
    pipeline, parts = build_pipeline(responses=[ok_response()], readable_dirs=dirs)

    pipeline.handle(make_ctx(user="U1"))

    assert parts["runner"].calls[0].readable_dirs == dirs


def test_설정이_없으면_비어_있다() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response()])

    pipeline.handle(make_ctx(user="U1"))

    assert parts["runner"].calls[0].readable_dirs == ()


def test_Application이_상태_경로를_파이프라인에_넘긴다(tmp_path) -> None:
    """Building a part differs from wiring it into the assembly. The review engine passes
    this value but the main pipeline did not.
    """
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    profile = write_profile(tmp_path)
    app = Application(profile, FakeSlackClient())

    assert app.pipeline().readable_dirs == (
        profile.paths.persona, profile.paths.prompts, profile.paths.watch_out,
    )


def test_프로필_추가_읽기_경로가_상태_경로_뒤에_붙는다(tmp_path) -> None:
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    extra = [str(tmp_path / "spec-a"), "~/spec-b"]
    profile = write_profile(tmp_path, extra_readable_dirs=extra)
    app = Application(profile, FakeSlackClient())

    assert app.pipeline().readable_dirs == (
        profile.paths.persona, profile.paths.prompts, profile.paths.watch_out,
        tmp_path / "spec-a", Path("~/spec-b").expanduser(),
    )


def test_추가_읽기_경로는_상대경로를_거부한다(tmp_path) -> None:
    import pytest
    from test_application import write_profile

    from slack_cli_agent.config.profile import ConfigError

    with pytest.raises(ConfigError):
        write_profile(tmp_path, extra_readable_dirs=["relative/dir"])
