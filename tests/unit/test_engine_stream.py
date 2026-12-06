"""Engine output streaming and forced kill at the deadline, including child processes."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

from slack_cli_agent.engine import stream
from slack_cli_agent.engine.stream import run_streaming


def _살아있다(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Test정상종료:
    def test_표준출력을_줄_단위로_넘기고_결과를_모은다(self, tmp_path) -> None:
        줄: list[str] = []

        결과 = run_streaming(
            [sys.executable, "-c", "print('첫줄'); print('둘째줄')"],
            cwd=str(tmp_path),
            timeout=30,
            env=None,
            on_stdout_line=줄.append,
        )

        assert 결과.returncode == 0
        assert [받은.strip() for 받은 in 줄] == ["첫줄", "둘째줄"]
        assert "둘째줄" in 결과.stdout


class Test콜백없는실행:
    def test_콜백이_없어도_출력을_모은다(self, tmp_path) -> None:
        본문 = "import sys; print('본문'); print('오류', file=sys.stderr)"
        결과 = run_streaming(
            [sys.executable, "-c", 본문], cwd=str(tmp_path), timeout=30, env=None,
        )

        assert 결과.returncode == 0
        assert "본문" in 결과.stdout
        assert "오류" in 결과.stderr

    def test_콜백이_없어도_제한을_넘기면_죽인다(self, tmp_path) -> None:
        시작 = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=str(tmp_path),
                timeout=0.3,
                env=None,
            )

        assert time.monotonic() - 시작 < 10


class Test제한초과:
    def test_제한을_넘기면_프로세스를_죽이고_TimeoutExpired_를_낸다(self, tmp_path) -> None:
        시작 = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=str(tmp_path),
                timeout=0.3,
                env=None,
                on_stdout_line=lambda line: None,
            )

        # wait() 가 깨어나기를 기다리지 않는다. 제한 직후에 끝나야 한다.
        assert time.monotonic() - 시작 < 10

    def test_제한_직전까지_받은_출력은_예외에_담긴다(self, tmp_path) -> None:
        본문 = "import time; print('받은줄', flush=True); time.sleep(30)"
        with pytest.raises(subprocess.TimeoutExpired) as 예외:
            run_streaming(
                [sys.executable, "-c", 본문],
                cwd=str(tmp_path),
                timeout=1.0,
                env=None,
                on_stdout_line=lambda line: None,
            )

        assert "받은줄" in (예외.value.output or "")

    def test_엔진이_띄운_자식까지_같이_죽는다(self, tmp_path) -> None:
        """도구 실행이 자식으로 떠 있으면 엔진만 죽여도 그 자식이 남는다.
        프로세스 그룹째 죽이는지를 손자 pid 로 확인한다."""
        본문 = (
            "import subprocess, sys, time;"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']);"
            "print(child.pid, flush=True);"
            "time.sleep(30)"
        )
        손자: list[int] = []
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming(
                [sys.executable, "-c", 본문],
                cwd=str(tmp_path),
                timeout=1.0,
                env=None,
                on_stdout_line=lambda line: 손자.append(int(line.strip())),
            )

        assert 손자, "자식 pid 를 못 받았다"
        죽은 = False
        끝 = time.monotonic() + 5
        while time.monotonic() < 끝:
            if not _살아있다(손자[0]):
                죽은 = True
                break
            time.sleep(0.05)
        if not 죽은:
            os.kill(손자[0], signal.SIGKILL)
        assert 죽은 is True


def _기다려_죽음(pid: int, 초: float = 5.0) -> bool:
    끝 = time.monotonic() + 초
    while time.monotonic() < 끝:
        if not _살아있다(pid):
            return True
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    return False


class Test두단계종료:
    def test_기한에_먼저_SIGTERM_을_보내_정리할_틈을_준다(self, tmp_path) -> None:
        본문 = (
            "import signal, sys, time\n"
            "def 정리(*_):\n"
            "    print('정리하고끝', flush=True)\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, 정리)\n"
            "print('시작', flush=True)\n"
            "time.sleep(30)\n"
        )
        with pytest.raises(subprocess.TimeoutExpired) as 예외:
            run_streaming([sys.executable, "-c", 본문], cwd=str(tmp_path), timeout=1.0, env=None)

        assert "정리하고끝" in (예외.value.output or "")

    def test_SIGTERM_을_무시하면_유예_뒤_SIGKILL_로_끝낸다(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(stream, "TERM_GRACE_SEC", 0.5)
        본문 = (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('시작', flush=True)\n"
            "time.sleep(30)\n"
        )
        시작 = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming([sys.executable, "-c", 본문], cwd=str(tmp_path), timeout=1.0, env=None)

        assert time.monotonic() - 시작 < 8

    def test_리더가_먼저_끝나도_SIGTERM_을_무시한_자식은_SIGKILL_로_끝낸다(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(stream, "TERM_GRACE_SEC", 0.5)
        본문 = (
            "import subprocess, sys, time\n"
            "자식 = 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'\n"
            "child = subprocess.Popen([sys.executable, '-c', 자식], stdout=subprocess.DEVNULL)\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(30)\n"
        )
        손자: list[int] = []
        with pytest.raises(subprocess.TimeoutExpired):
            run_streaming(
                [sys.executable, "-c", 본문], cwd=str(tmp_path), timeout=1.5, env=None,
                on_stdout_line=lambda line: 손자.append(int(line.strip())),
            )

        assert 손자, "자식 pid 를 못 받았다"
        assert _기다려_죽음(손자[0]) is True


class Test출력수집_상한:
    def test_파이프를_쥔_자식이_남으면_잘림을_표시하고_그룹을_정리한다(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(stream, "_DRAIN_TIMEOUT_SEC", 0.3)
        본문 = (
            "import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "print(child.pid, flush=True)\n"
        )
        시작 = time.monotonic()
        결과 = run_streaming([sys.executable, "-c", 본문], cwd=str(tmp_path), timeout=30, env=None)

        assert time.monotonic() - 시작 < 8
        assert 결과.returncode == 0
        assert 결과.output_truncated is True
        손자 = int(결과.stdout.split()[0])
        assert _기다려_죽음(손자) is True

    def test_제때_끝나면_잘림이_아니다(self, tmp_path) -> None:
        결과 = run_streaming([sys.executable, "-c", "print('끝')"], cwd=str(tmp_path), timeout=30, env=None)

        assert 결과.output_truncated is False
