"""Readable directories reach the request.

readable_dirs was empty at the same spot as the allowed tool list. claude receives it
as --add-dir and codex and gemini as a system instruction sentence, so when empty,
persona and prompt files outside the working directory cannot be read.
"""

from __future__ import annotations

from pathlib import Path

from pipeline_builders import build_pipeline, make_ctx, ok_response


def test_configured_read_path_is_carried_in_request() -> None:
    dirs = (Path("/tmp/읽기-가-고유"), Path("/tmp/읽기-나-고유"))
    pipeline, parts = build_pipeline(responses=[ok_response()], readable_dirs=dirs)

    pipeline.handle(make_ctx(user="U1"))

    assert parts["runner"].calls[0].readable_dirs == dirs


def test_empty_without_config() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response()])

    pipeline.handle(make_ctx(user="U1"))

    assert parts["runner"].calls[0].readable_dirs == ()


def test_application_passes_state_path_to_pipeline(tmp_path) -> None:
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


def test_profile_additional_reading_path_is_attached_after_the_state_path(tmp_path) -> None:
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    extra = [str(tmp_path / "spec-a"), "~/spec-b"]
    profile = write_profile(tmp_path, extra_readable_dirs=extra)
    app = Application(profile, FakeSlackClient())

    assert app.pipeline().readable_dirs == (
        profile.paths.persona, profile.paths.prompts, profile.paths.watch_out,
        tmp_path / "spec-a", Path("~/spec-b").expanduser(),
    )


def test_additional_read_path_rejects_relative_path(tmp_path) -> None:
    import pytest
    from test_application import write_profile

    from slack_cli_agent.core.errors import ConfigError

    with pytest.raises(ConfigError):
        write_profile(tmp_path, extra_readable_dirs=["relative/dir"])
