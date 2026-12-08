from __future__ import annotations

from slack_cli_agent.review.ledger import ReviewLedger, ReviewRecord


def recorded(ledger: ReviewLedger, kind: str, channel: str, target_ts: str) -> ReviewRecord:
    record = ledger.find(kind, channel, target_ts)
    assert record is not None
    return record


def header_body_lines(header: str) -> list[str]:
    return [
        line
        for line in header.splitlines()
        if line.strip() and not line.startswith("# ") and line.strip() != "---"
    ]


def assert_header_is_one_table(header: str) -> None:
    """Requester lines appended as plain text after the table once split one header into two forms of the same value.
    Fail if that form returns.
    """
    lines = header_body_lines(header)
    assert lines, "머리말에 표가 없다"
    assert all(line.startswith("|") for line in lines), f"표 밖에 있는 줄이 있다 : {lines}"
