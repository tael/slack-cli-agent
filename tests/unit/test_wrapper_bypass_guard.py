"""Absolute-path calls that skip a PATH wrapper must be blocked."""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.guard.pretool.wrapper_bypass_guard import find_bypass


def _wrapper(d: Path, name: str, body: str) -> None:
    p = d / name
    p.write_text(body)
    p.chmod(0o755)


def test_with_a_wrapper_an_absolute_path_call_is_blocked(tmp_path: Path) -> None:
    _wrapper(tmp_path, "ssh", "#!/bin/bash\nexec /usr/bin/ssh -F cfg \"$@\"\n")
    path = f"{tmp_path}:/usr/bin:/bin"
    hit = find_bypass("/usr/bin/ssh agentuser@192.0.2.183 true", path)
    assert hit and hit[0] == "/usr/bin/ssh"
    assert find_bypass("cd x && /usr/bin/ssh h", path)


def test_passes_when_called_by_name_or_using_escape_hatch(tmp_path: Path) -> None:
    _wrapper(tmp_path, "ssh", "#!/bin/bash\nexec /usr/bin/ssh \"$@\"\n")
    path = f"{tmp_path}:/usr/bin"
    assert find_bypass("ssh agentuser@192.0.2.183 true", path) is None
    assert find_bypass("WRAPPER_BYPASS=재현 /usr/bin/ssh h", path) is None


def test_an_executable_other_than_the_wrapper_passes(tmp_path: Path) -> None:
    _wrapper(tmp_path, "python3", "#!/bin/bash\nexec /opt/homebrew/bin/python3 \"$@\"\n")
    assert find_bypass("/usr/bin/python3 -V", f"{tmp_path}:/usr/bin") is None


def test_it_passes_when_the_real_binary_comes_first(tmp_path: Path) -> None:
    _wrapper(tmp_path, "ssh", "#!/bin/bash\nexec /usr/bin/ssh \"$@\"\n")
    assert find_bypass("/usr/bin/ssh h", f"/usr/bin:{tmp_path}") is None
