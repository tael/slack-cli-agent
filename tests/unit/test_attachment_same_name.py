"""Two files with the same name in one message both reach the engine."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from slack_cli_agent.slack.attachments import AttachmentStore, DownloadResult


def _store(tmp_path: Path, payload: dict[str, bytes]) -> AttachmentStore:
    return AttachmentStore(
        attach_dir=tmp_path / "attach",
        token_provider=lambda: "xoxb-token",
        downloader=lambda url, token: DownloadResult("image/png", payload[url]),
    )


def test_same_name_files_keep_their_own_bytes_and_metadata(tmp_path: Path) -> None:
    store = _store(tmp_path, {"https://slack/F1": b"first", "https://slack/F2": b"second-longer"})
    event = {"ts": "1700000000.0", "files": [
        {"id": "F1", "name": "image.png", "url_private_download": "https://slack/F1", "size": 5},
        {"id": "F2", "name": "image.png", "url_private_download": "https://slack/F2", "size": 13},
    ]}

    files, missed = store.download(event)

    assert missed == 0
    assert [f["id"] for f in files] == ["F1", "F2"]
    assert [f["name"] for f in files] == ["image.png", "image.png"]
    paths = [Path(f["local_path"]) for f in files]
    assert paths[0] != paths[1]
    assert [p.read_bytes() for p in paths] == [b"first", b"second-longer"]
    # Cleanup's */* glob only removes files directly under the message dir.
    assert {p.parent for p in paths} == {(tmp_path / "attach" / "1700000000.0").resolve()}


@pytest.mark.parametrize(("first", "second"), [
    ("Image.png", "image.png"),
    (unicodedata.normalize("NFC", "사진.png"), unicodedata.normalize("NFD", "사진.png")),
])
def test_names_one_filesystem_treats_as_equal_get_distinct_files(tmp_path: Path, first: str, second: str) -> None:
    store = _store(tmp_path, {"https://slack/F1": b"one", "https://slack/F2": b"two"})
    event = {"ts": "1700000000.0", "files": [
        {"id": "F1", "name": first, "url_private_download": "https://slack/F1", "size": 3},
        {"id": "F2", "name": second, "url_private_download": "https://slack/F2", "size": 3},
    ]}

    files, _ = store.download(event)

    paths = [Path(f["local_path"]) for f in files]
    # Distinct even where the filesystem ignores case and normalization, as macOS does by default.
    assert len({unicodedata.normalize("NFC", p.name).casefold() for p in paths}) == 2
    assert [p.read_bytes() for p in paths] == [b"one", b"two"]


def _long_name(unit: str, total_bytes: int, ext: str = ".png") -> str:
    count = (total_bytes - len(ext.encode())) // len(unit.encode())
    stem = unit * count
    return stem + "a" * (total_bytes - len(stem.encode()) - len(ext.encode())) + ext


@pytest.mark.parametrize("unit", ["a", "가"])
def test_max_length_names_stay_within_limit_and_keep_extension(tmp_path: Path, unit: str) -> None:
    name = _long_name(unit, 255)
    store = _store(tmp_path, {"https://slack/F1": b"one", "https://slack/F2": b"two"})
    event = {"ts": "1700000000.0", "files": [
        {"id": "F1", "name": name, "url_private_download": "https://slack/F1", "size": 3},
        {"id": "F2", "name": name, "url_private_download": "https://slack/F2", "size": 3},
    ]}

    files, missed = store.download(event)

    assert missed == 0
    assert [f["id"] for f in files] == ["F1", "F2"]
    paths = [Path(f["local_path"]) for f in files]
    assert [p.read_bytes() for p in paths] == [b"one", b"two"]
    assert all(len(p.name.encode()) <= 255 and p.suffix == ".png" for p in paths)
    assert paths[0] != paths[1]


def test_shortened_names_do_not_collide_with_each_other(tmp_path: Path) -> None:
    base = "a" * 300
    store = _store(tmp_path, {"https://slack/F1": b"one", "https://slack/F2": b"two"})
    event = {"ts": "1700000000.0", "files": [
        {"id": "F1", "name": base + "x.png", "url_private_download": "https://slack/F1", "size": 3},
        {"id": "F2", "name": base + "y.png", "url_private_download": "https://slack/F2", "size": 3},
    ]}

    files, _ = store.download(event)

    paths = [Path(f["local_path"]) for f in files]
    assert [p.read_bytes() for p in paths] == [b"one", b"two"]
    assert all(len(p.name.encode()) <= 255 for p in paths)
