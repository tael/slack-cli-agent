"""The owner event shape log follows the configured owner id, and is off without one."""

from __future__ import annotations

import logging

import pytest

from slack_cli_agent.slack.gateway import SlackGateway

SHAPE_LOG = "소유자 이벤트 구조"


def _shape_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if SHAPE_LOG in r.getMessage()]


def test_event_from_a_user_other_than_the_configured_owner_is_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gateway = SlackGateway(client=None, owner_user_id="U0EXAMPLE1")
    with caplog.at_level(logging.INFO):
        gateway.handle_events_api({"event": {"type": "message", "channel": "C1", "user": "U0EXAMPLE2"}})
    assert not _shape_records(caplog)


def test_event_with_empty_user_is_not_logged_when_no_owner_is_configured(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gateway = SlackGateway(client=None)
    with caplog.at_level(logging.INFO):
        gateway.handle_events_api({"event": {"type": "message", "channel": "C1", "user": ""}})
    assert not _shape_records(caplog)


def test_event_from_the_configured_owner_is_logged_even_when_it_differs_per_profile(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gateway = SlackGateway(client=None, owner_user_id="U0EXAMPLE2")
    with caplog.at_level(logging.INFO):
        gateway.handle_events_api({"event": {"type": "message", "channel": "C1", "user": "U0EXAMPLE2"}})
    assert len(_shape_records(caplog)) == 1
