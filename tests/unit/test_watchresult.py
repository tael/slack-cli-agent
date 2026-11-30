"""Background watch outcome is read from the __SCA_WATCH_EXIT__ marker, not from model tags."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.reliability.watchresult import (
    WatchOutcome,
    WatchResultReader,
    background_command,
)


def _끝날_때까지_읽는다(리더: WatchResultReader, run_id: str = "r1") -> WatchOutcome:
    """With `nohup ... &` the child creates the result file only after the launching shell exits,
    so NOT_LAUNCHED is also a not-yet-finished state here."""
    import time

    결과 = 리더.read(run_id)
    for _ in range(400):
        if 결과 not in (WatchOutcome.RUNNING, WatchOutcome.NOT_LAUNCHED):
            return 결과
        time.sleep(0.05)
        결과 = 리더.read(run_id)
    return 결과


@pytest.fixture
def 결과자리(tmp_path):
    return tmp_path / ".watch-out"


@pytest.fixture
def 리더(결과자리):
    return WatchResultReader(결과자리)


class Test경로계산:
    def test_run_id로_경로를_만든다(self, 결과자리, 리더) -> None:
        assert 리더.path_for("9f3a2b") == 결과자리 / "9f3a2b.out"

    def test_run_id가_비면_None이다(self, 결과자리, 리더) -> None:
        assert 리더.path_for("") is None


    def test_run_id에_경로구분자가_있으면_None이다(self, 결과자리, 리더) -> None:
        assert 리더.path_for("../etc/passwd") is None
        assert 리더.path_for("a/b") is None

    def test_run_id에_상위경로_표시만_있어도_None이다(self, 결과자리, 리더) -> None:
        assert 리더.path_for("..") is None


class Test판정:
    def test_run_id가_비면_UNKNOWN이다(self, 결과자리, 리더) -> None:
        assert 리더.read("") is WatchOutcome.UNKNOWN


    def test_run_id가_경로탈출을_시도하면_UNKNOWN이다(self, 결과자리, 리더) -> None:
        assert 리더.read("../secret") is WatchOutcome.UNKNOWN

    def test_파일이_없으면_NOT_LAUNCHED다(self, 결과자리, 리더) -> None:
        assert 리더.read("9f3a2b") is WatchOutcome.NOT_LAUNCHED

    def test_marker가_없으면_RUNNING이다(self, 결과자리, 리더) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text("아직 실행 중\n")
        assert 리더.read("9f3a2b") is WatchOutcome.RUNNING

    def test_marker값이_0이면_SUCCEEDED이다(self, 결과자리, 리더) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text("배포 완료\n__SCA_WATCH_EXIT__=0\n")
        assert 리더.read("9f3a2b") is WatchOutcome.SUCCEEDED

    def test_marker값이_0이아니면_FAILED이다(self, 결과자리, 리더) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text("에러 발생\n__SCA_WATCH_EXIT__=1\n")
        assert 리더.read("9f3a2b") is WatchOutcome.FAILED

    def test_음수도_FAILED로_본다(self, 결과자리, 리더) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text("__SCA_WATCH_EXIT__=-1\n")
        assert 리더.read("9f3a2b") is WatchOutcome.FAILED

    def test_marker가_여러번_나오면_마지막_값을_쓴다(self, 결과자리, 리더) -> None:
        """Command output may echo the marker; only the last one is the real exit status."""
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text(
            "echo 로 찍힌 옛 marker: __SCA_WATCH_EXIT__=1\n계속 실행\n__SCA_WATCH_EXIT__=0\n"
        )
        assert 리더.read("9f3a2b") is WatchOutcome.SUCCEEDED

    def test_marker값이_정수가_아니면_그_줄을_무시한다(self, 결과자리, 리더) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text("__SCA_WATCH_EXIT__=abc\n")
        assert 리더.read("9f3a2b") is WatchOutcome.RUNNING

    def test_무효marker_뒤에_유효marker가_있으면_그것을_쓴다(self, 결과자리, 리더) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text("__SCA_WATCH_EXIT__=abc\n__SCA_WATCH_EXIT__=2\n")
        assert 리더.read("9f3a2b") is WatchOutcome.FAILED

    def test_인코딩오류_바이트가_섞여도_죽지_않는다(self, 결과자리, 리더) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_bytes(b"\xff\xfe\x00\xff\xff\n__SCA_WATCH_EXIT__=0\n")
        assert 리더.read("9f3a2b") is WatchOutcome.SUCCEEDED

    def test_읽기권한이_없으면_UNKNOWN이고_경고를_남긴다(
        self, 결과자리, 리더, caplog
    ) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text("__SCA_WATCH_EXIT__=0\n")
        경로.chmod(0o000)
        try:
            with caplog.at_level(logging.WARNING):
                assert 리더.read("9f3a2b") is WatchOutcome.UNKNOWN
            assert any(
                record.levelno == logging.WARNING for record in caplog.records
            )
        finally:
            경로.chmod(0o644)


class Test백그라운드명령생성:
    def test_기본_형태를_만든다(self) -> None:
        결과 = background_command("echo hi", "9f3a2b", ".watch-out")
        assert 결과.startswith('mkdir -p ".watch-out"\n')
        assert 'cat > ".watch-out/9f3a2b.sh" <<\'SCA_CMD_EOF\'\necho hi\nSCA_CMD_EOF' in 결과
        assert 'nohup sh -c \'bash -o pipefail ".watch-out/9f3a2b.sh";' in 결과
        assert '> ".watch-out/9f3a2b.out" 2>&1 &' in 결과
        assert "__SCA_WATCH_EXIT__=%s" in 결과

    def test_결과디렉터리는_받은_값을_쓴다(self) -> None:
        """A default would silently diverge from the directory the prompt note tells the model to use."""
        결과 = background_command("echo hi", "9f3a2b", "/tmp/sca-out")
        assert 'mkdir -p "/tmp/sca-out"' in 결과
        assert '> "/tmp/sca-out/9f3a2b.out" 2>&1 &' in 결과

    def test_명령안의_작은따옴표가_안전하게_처리된다(self, tmp_path) -> None:
        """Inlining the command into `sh -c` breaks its single-quote nesting, so run it through sh."""
        import subprocess

        명령 = "echo 'it'\\''s broken'"
        결과 = background_command(명령, "9f3a2b", str(tmp_path / ".watch-out")).rstrip(" &\n")
        subprocess.run(결과, shell=True, cwd=tmp_path, check=True)
        내용 = (tmp_path / ".watch-out" / "9f3a2b.out").read_text()
        assert "it's broken" in 내용
        assert "__SCA_WATCH_EXIT__=0" in 내용

    def test_exit해도_marker가_남는다(self) -> None:
        """The outer wrapper prints the status even when the script itself calls exit."""
        결과 = background_command("exit 3", "9f3a2b", ".watch-out")
        assert 'status=$?; printf "\\n__SCA_WATCH_EXIT__=%s\\n" "$status"; exit "$status"' in 결과

    def test_heredoc_종료표시가_명령에_있으면_거부한다(self) -> None:
        """That line inside the command would end the heredoc and leak the rest to the shell."""
        import pytest

        with pytest.raises(ValueError):
            background_command("echo a\nSCA_CMD_EOF\nrm -rf /", "9f3a2b", ".watch-out")


class Test이름검증이_명령에도_걸린다:
    """읽을 때만 거르면 쓰는 쪽이 그대로 통과한다. 결과 디렉터리 밖으로
    리다이렉트하는 명령이 만들어진다."""

    def test_경로를_품은_이름은_거부한다(self) -> None:
        import pytest

        from slack_cli_agent.reliability.watchresult import background_command

        for 나쁜이름 in ("../evil", "a/b", "", ".", ".."):
            with pytest.raises(ValueError):
                background_command("ls", 나쁜이름, ".watch-out")

    def test_정상_이름은_명령을_만든다(self) -> None:
        from slack_cli_agent.reliability.watchresult import background_command

        명령 = background_command("ls", "9f3a2b", ".watch-out")
        assert ".watch-out/9f3a2b.out" in 명령


class Test표식은_줄_단독일_때만_센다:
    """명령 출력 안에 그 문자열이 섞여 나올 수 있다. 실제 표식은 자기 줄에
    단독으로 찍힌다."""

    def test_앞에_다른_글자가_붙은_줄은_무시한다(self, tmp_path) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome, WatchResultReader

        자리 = tmp_path / ".watch-out"
        자리.mkdir()
        (자리 / "r1.out").write_text(
            "작업 중\necho __SCA_WATCH_EXIT__=0\n", encoding="utf-8"
        )

        assert WatchResultReader(tmp_path / ".watch-out").read("r1") is WatchOutcome.RUNNING


class Test표식_문자열이_프롬프트와_같다:
    """두 자리에 따로 박힌 문자열은 한쪽만 고치면 조용히 어긋난다. 어긋나면
    모델이 찍는 표식을 코드가 못 읽어 모든 감시가 진행 중으로 남는다."""

    def test_프롬프트_안내에_같은_표식이_있다(self) -> None:
        from pathlib import Path

        from slack_cli_agent.reliability.watchresult import MARKER_PREFIX

        본문 = (
            Path(__file__).resolve().parents[2]
            / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
        ).read_text(encoding="utf-8")
        assert MARKER_PREFIX in 본문


class Test띄웠는지_판정:
    """Whether a background job launched is judged from the result file alone: the shell
    redirection creates it as soon as nohup runs. The script file comes earlier, so
    only that means nohup failed or the model stopped midway. Tag registration
    depends on model cooperation, so it is not evidence.
    """

    def test_결과_파일이_있으면_띄운_것이다(self, 결과자리, 리더) -> None:
        자리 = 결과자리
        자리.mkdir()
        (자리 / "9f3a2b.out").write_text("", encoding="utf-8")
        assert 리더.launched("9f3a2b") is True

    def test_스크립트만_있으면_안_띄운_것이다(self, 결과자리, 리더) -> None:
        """등록하면 결과 파일이 영영 안 생겨 24시간 뒤 포기 알림만 나간다."""
        자리 = 결과자리
        자리.mkdir()
        (자리 / "9f3a2b.sh").write_text("sleep 50\n", encoding="utf-8")
        assert 리더.launched("9f3a2b") is False

    def test_아무것도_없으면_안_띄운_것이다(self, 결과자리, 리더) -> None:
        assert 리더.launched("9f3a2b") is False

    def test_다른_이름의_파일은_세지_않는다(self, 결과자리, 리더) -> None:
        """이름을 코드가 발급하는 이유다. 남의 결과를 내 것으로 읽으면 안 된다."""
        자리 = 결과자리
        자리.mkdir()
        (자리 / "다른이름.out").write_text("", encoding="utf-8")
        assert 리더.launched("9f3a2b") is False

    def test_디렉터리는_결과_파일이_아니다(self, 결과자리, 리더) -> None:
        """exists 는 디렉터리에도 참이다. 읽을 수 없는 것을 증거로 쓰지 않는다."""
        자리 = 결과자리 / "9f3a2b.out"
        자리.mkdir(parents=True)
        assert 리더.launched("9f3a2b") is False

    def test_쓸_수_없는_이름은_False다(self, 결과자리, 리더) -> None:
        assert 리더.launched("../evil") is False
        assert 리더.launched("") is False


class Test고아파일정리:
    """When the watch tag never appears or registration fails, the launched job's
    result and script files stay in .watch-out unseen.
    """

    def _파일(self, 결과자리: Path, 이름: str, 나이초: float, 지금: float) -> Path:
        자리 = 결과자리
        자리.mkdir(exist_ok=True)
        경로 = 자리 / 이름
        경로.write_text("내용", encoding="utf-8")
        import os

        os.utime(경로, (지금 - 나이초, 지금 - 나이초))
        return 경로

    def test_보관_기간이_지난_파일을_지운다(self, 결과자리, 리더) -> None:
        지금 = 1_700_000_000.0
        낡은것 = self._파일(결과자리, "낡음.out", 200_000, 지금)
        지운수 = 리더.cleanup(older_than_sec=172_800, now=지금)
        assert not 낡은것.exists()
        assert 지운수 == 1

    def test_기간_안의_파일은_남긴다(self, 결과자리, 리더) -> None:
        """감시 작업은 최대 24시간 살아 있다. 그 안의 파일을 지우면 아직 도는
        작업의 결과를 못 읽는다."""
        지금 = 1_700_000_000.0
        최근것 = self._파일(결과자리, "최근.out", 3_600, 지금)
        assert 리더.cleanup(older_than_sec=172_800, now=지금) == 0
        assert 최근것.exists()

    def test_스크립트_파일도_함께_지운다(self, 결과자리, 리더) -> None:
        지금 = 1_700_000_000.0
        스크립트 = self._파일(결과자리, "낡음.sh", 200_000, 지금)
        리더.cleanup(older_than_sec=172_800, now=지금)
        assert not 스크립트.exists()

    def test_디렉터리가_없어도_터지지_않는다(self, 결과자리, 리더) -> None:
        assert 리더.cleanup(older_than_sec=172_800, now=1_700_000_000.0) == 0



class Test한_번도_안_띄운_것과_도는_중을_가른다:
    """The result file exists only when a background command is launched with nohup.
    A condition watch registered by tag alone has none; treating both as RUNNING
    would leave it unattended.
    """

    def test_파일이_없으면_NOT_LAUNCHED다(self, 결과자리, 리더) -> None:
        assert 리더.read("9f3a2b") is WatchOutcome.NOT_LAUNCHED

    def test_파일은_있고_표식만_없으면_RUNNING이다(self, 결과자리, 리더) -> None:
        경로 = 리더.path_for("9f3a2b")
        경로.parent.mkdir(parents=True)
        경로.write_text("도는 중\n", encoding="utf-8")
        assert 리더.read("9f3a2b") is WatchOutcome.RUNNING


class Test안내문대로_띄우면_실패가_실패로_남는다:
    """The run line from the guidance note must surface pipe failures; piping each
    check through tail made the exit status tail's.
    """

    NOTE = (
        Path(__file__).resolve().parents[2]
        / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
    )

    def _실행줄(self, run_id: str, out_dir: Path) -> str:
        for 줄 in self.NOTE.read_text(encoding="utf-8").splitlines():
            if 줄.strip().startswith("nohup "):
                return (
                    줄.strip()
                    .replace("<<WATCH_RUN_ID>>", run_id)
                    .replace("<<WATCH_OUT_DIR>>", str(out_dir))
                )
        raise AssertionError("안내문에 실행 줄이 없다")

    def _돌린다(self, tmp_path: Path, 스크립트: str) -> WatchOutcome:
        import subprocess

        자리 = tmp_path / ".watch-out"
        자리.mkdir()
        (자리 / "r1.sh").write_text(스크립트, encoding="utf-8")
        subprocess.run(self._실행줄("r1", 자리), shell=True, cwd=tmp_path, check=True)
        결과 = _끝날_때까지_읽는다(WatchResultReader(자리))
        if 결과 in (WatchOutcome.RUNNING, WatchOutcome.NOT_LAUNCHED):
            출력 = 자리 / "r1.out"
            raise AssertionError(
                f"표식이 안 남았다 : {출력.read_text() if 출력.exists() else '결과 파일 없음'!r}"
            )
        return 결과

    def test_파이프_앞이_실패하면_실패로_남는다(self, tmp_path: Path) -> None:
        결과 = self._돌린다(tmp_path, "python3 -c 'import sys; sys.exit(3)' | tail -1\n")
        assert 결과 is WatchOutcome.FAILED, (tmp_path / ".watch-out/r1.out").read_text()

    def test_전부_성공하면_성공으로_남는다(self, tmp_path: Path) -> None:
        결과 = self._돌린다(tmp_path, "echo 확인 | tail -1\n")
        assert 결과 is WatchOutcome.SUCCEEDED

    def test_검사를_여러_개_이어_붙이는_법이_안내에_있다(self) -> None:
        """파이프를 고쳐도 앞 검사의 실패는 마지막 검사가 성공하면 덮인다.
        안내문에 실패를 모으는 형태가 없으면 모델이 매번 다르게 쓴다."""
        본문 = self.NOTE.with_name("watch_background_rules.md").read_text(encoding="utf-8")
        assert "status=$((status" in 본문 or "|| status=1" in 본문


class Test결과는_봇_상태_디렉터리에_모인다:
    """Result files must not land in the working directory. One absolute location makes
    them independent of workdir, and the per-request run_id keeps them apart.
    """

    def test_경로가_workdir_와_무관하다(self, tmp_path: Path) -> None:
        리더 = WatchResultReader(tmp_path / "watch-out")
        assert 리더.path_for("9f3a2b") == tmp_path / "watch-out" / "9f3a2b.out"

    def test_run_id가_경로_조각이면_거부한다(self, tmp_path: Path) -> None:
        리더 = WatchResultReader(tmp_path / "watch-out")
        assert 리더.path_for("../밖") is None

    def test_정리도_한_디렉터리만_본다(self, tmp_path: Path) -> None:
        자리 = tmp_path / "watch-out"
        자리.mkdir()
        (자리 / "old.out").write_text("x", encoding="utf-8")
        import os
        os.utime(자리 / "old.out", (0, 0))
        리더 = WatchResultReader(자리)
        assert 리더.cleanup(older_than_sec=60) == 1

    def test_기동_때_디렉터리를_만든다(self, tmp_path: Path) -> None:
        """지금은 모델의 mkdir -p 가 유일한 생성자다."""
        자리 = tmp_path / "watch-out"
        WatchResultReader(자리).ensure_dir()
        assert 자리.is_dir()


class Test안내문과_코드가_같은_자리를_가리킨다:
    """The note sets where the model writes and the reader where it reads; a mismatch
    silently drops watch registration.
    """

    NOTE = (
        Path(__file__).resolve().parents[2]
        / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
    )

    def test_안내문에_디렉터리_슬롯이_있다(self) -> None:
        본문 = self.NOTE.read_text(encoding="utf-8")
        assert "<<WATCH_OUT_DIR>>" in 본문

    def test_안내문에_박힌_경로가_남아_있지_않다(self) -> None:
        assert ".watch-out" not in self.NOTE.read_text(encoding="utf-8")

    def test_치환한_결과가_리더가_읽는_경로와_같다(self, tmp_path: Path) -> None:
        리더 = WatchResultReader(tmp_path / "watch-out")
        본문 = (
            self.NOTE.read_text(encoding="utf-8")
            .replace("<<WATCH_OUT_DIR>>", str(리더.result_dir))
            .replace("<<WATCH_RUN_ID>>", "r1")
        )
        assert str(리더.path_for("r1")) in 본문

    def test_명령_생성기도_같은_자리를_쓴다(self, tmp_path: Path) -> None:
        리더 = WatchResultReader(tmp_path / "watch-out")
        명령 = background_command("echo hi", "r1", str(리더.result_dir))
        assert str(리더.path_for("r1")) in 명령


class Test경로에_공백이_있어도_같은_자리에_남는다:
    """The state directory sits under home, so the username may contain spaces. An
    unquoted substitution in the note splits arguments and writes to the wrong place
    while the reader looks at the right one.
    """

    NOTE = (
        Path(__file__).resolve().parents[2]
        / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
    )

    def _실행줄(self, run_id: str, out_dir: Path) -> str:
        for 줄 in self.NOTE.read_text(encoding="utf-8").splitlines():
            if 줄.strip().startswith("nohup "):
                return (
                    줄.strip()
                    .replace("<<WATCH_RUN_ID>>", run_id)
                    .replace("<<WATCH_OUT_DIR>>", str(out_dir))
                )
        raise AssertionError("안내문에 실행 줄이 없다")

    def _기다린다(self, 리더: WatchResultReader) -> WatchOutcome:
        return _끝날_때까지_읽는다(리더)

    def test_안내문대로_띄우면_결과가_제자리에_남는다(self, tmp_path: Path) -> None:
        import subprocess

        자리 = tmp_path / "example user" / "watch-out"
        자리.mkdir(parents=True)
        (자리 / "r1.sh").write_text("echo 확인\n", encoding="utf-8")
        subprocess.run(self._실행줄("r1", 자리), shell=True, cwd=tmp_path, check=True)
        assert self._기다린다(WatchResultReader(자리)) is WatchOutcome.SUCCEEDED

    def test_명령_생성기도_공백을_견딘다(self, tmp_path: Path) -> None:
        import subprocess

        자리 = tmp_path / "example user" / "watch-out"
        명령 = background_command("echo 확인", "r1", str(자리))
        subprocess.run(명령, shell=True, cwd=tmp_path, check=True)
        assert self._기다린다(WatchResultReader(자리)) is WatchOutcome.SUCCEEDED


class Test생성기와_안내문이_같은_실행_형태를_쓴다:
    """Fixing only one of generator and note makes the model's form and the code's form
    diverge.
    """

    NOTE = (
        Path(__file__).resolve().parents[2]
        / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
    )

    def test_생성기도_파이프_실패를_올린다(self) -> None:
        본문 = self.NOTE.read_text(encoding="utf-8")
        assert "pipefail" in 본문
        assert "pipefail" in background_command("echo hi", "r1", "/tmp/o")

    def test_파이프_앞_실패가_생성기_명령에서도_실패로_남는다(self, tmp_path: Path) -> None:
        import subprocess

        자리 = tmp_path / "watch-out"
        명령 = background_command("python3 -c 'import sys; sys.exit(3)' | tail -1", "r1", str(자리))
        subprocess.run(명령, shell=True, cwd=tmp_path, check=True)
        assert _끝날_때까지_읽는다(WatchResultReader(자리)) is WatchOutcome.FAILED


class Test숨김_파일은_낯선_것으로_세지_않는다:
    """A .DS_Store warning on every sweep would stop warnings being read as signals."""

    def test_DS_Store_는_경고를_내지_않는다(self, tmp_path: Path, caplog: Any) -> None:
        자리 = tmp_path / "watch-out"
        자리.mkdir()
        (자리 / ".DS_Store").write_bytes(b"x")
        with caplog.at_level(logging.WARNING):
            WatchResultReader(자리).cleanup(older_than_sec=60)
        assert "결과 파일이 아닌 것" not in caplog.text

    def test_낯선_보통_파일은_그대로_경고한다(self, tmp_path: Path, caplog: Any) -> None:
        자리 = tmp_path / "watch-out"
        자리.mkdir()
        (자리 / "메모.txt").write_text("x", encoding="utf-8")
        with caplog.at_level(logging.WARNING):
            WatchResultReader(자리).cleanup(older_than_sec=60)
        assert "결과 파일이 아닌 것" in caplog.text
