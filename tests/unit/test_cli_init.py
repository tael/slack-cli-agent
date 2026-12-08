"""`slack-cli-agent init` creates the profile skeleton and the state directory tree."""

from __future__ import annotations

import io
import json
from pathlib import Path

from slack_cli_agent.cli import SlackCliAgent


def run_init(
    profile_dir: Path, state_dir: Path, name: str = "example", work_root: Path | None = None
) -> tuple[int, str]:
    out = io.StringIO()
    argv = [
        "init",
        "--name",
        name,
        "--profile-dir",
        str(profile_dir),
        "--state-dir",
        str(state_dir),
    ]
    if work_root is not None:
        argv += ["--work-root", str(work_root)]
    code = SlackCliAgent().run(argv, stdout=out)
    return code, out.getvalue()


class TestInitCommand:
    def test_creates_a_profile_file(self, tmp_path: Path) -> None:
        profile_dir = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        code, _ = run_init(profile_dir, state_dir)
        assert code == 0
        profile_path = profile_dir / "example.json"
        assert profile_path.is_file()
        data = json.loads(profile_path.read_text(encoding="utf-8"))
        assert data["name"] == "example"
        assert "primary_engine" in data

    def test_makes_state_directory_skeleton(self, tmp_path: Path) -> None:
        profile_dir = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        run_init(profile_dir, state_dir)
        assert (state_dir / "prompts").is_dir()
        assert (state_dir / "persona").is_dir()
        assert (state_dir / "persona" / "knowledge").is_dir()
        assert (state_dir / "persona" / "learned").is_dir()
        assert (state_dir / "engine").is_dir()

    def test_does_not_overwrite_existing_profile_file(self, tmp_path: Path) -> None:
        profile_dir = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        profile_dir.mkdir(parents=True)
        profile_path = profile_dir / "example.json"
        original = '{"name": "example", "owner_user_id": "U_기존값"}'
        profile_path.write_text(original, encoding="utf-8")

        code, out = run_init(profile_dir, state_dir)

        assert code == 0
        assert profile_path.read_text(encoding="utf-8") == original
        assert "건너뛰" in out

    def test_file_inside_existing_state_directory_is_untouched(self, tmp_path: Path) -> None:
        profile_dir = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        prompts_dir = state_dir / "prompts"
        prompts_dir.mkdir(parents=True)
        existing_prompt = prompts_dir / "owner_note.md"
        existing_prompt.write_text("사람이 직접 쓴 내용", encoding="utf-8")

        run_init(profile_dir, state_dir)

        assert existing_prompt.read_text(encoding="utf-8") == "사람이 직접 쓴 내용"

    def test_running_twice_prints_that_everything_is_skipped(self, tmp_path: Path) -> None:
        profile_dir = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        run_init(profile_dir, state_dir)
        code, out = run_init(profile_dir, state_dir)
        assert code == 0
        assert "건너뛰" in out

    def test_output_is_korean_and_guides_the_value_to_fill_next(self, tmp_path: Path) -> None:
        profile_dir = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        _, out = run_init(profile_dir, state_dir)
        assert "SLACK_BOT_TOKEN" in out
        assert "owner_user_id" in out


class TestCreatedProfileCanStartImmediately:
    """Broke once: the default work root sat inside $HOME, so preflight rejected a fresh
    install.
    """

    def test_preflight_passes_when_required_values_are_filled(self, tmp_path: Path) -> None:
        profile_dir = tmp_path / "profiles"
        # conftest repoints HOME at tmp_path, so the work root must sit outside tmp_path.
        work_root = tmp_path.parent / f"{tmp_path.name}-init-work"
        code, _ = run_init(profile_dir, tmp_path / "state", work_root=work_root)
        assert code == 0

        # Fill only what the skeleton left blank; overriding work_root here would stop this
        # test from exercising the skeleton's own default.
        path = profile_dir / "example.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["primary_engine"]["model"] = "m"
        data["primary_engine"]["binary"] = "python3"
        data["owner_user_id"] = "U1"
        data["troubleshoot_channel"] = "C1"
        path.write_text(json.dumps(data), encoding="utf-8")

        out = io.StringIO()
        result = SlackCliAgent().run(
            ["preflight", "--profile", "example", "--profile-dir", str(profile_dir)], stdout=out
        )
        assert result == 0, out.getvalue()

    def test_actually_makes_job_slot(self, tmp_path: Path) -> None:
        """Writing the path without creating it makes preflight fail on a missing work root."""
        work_root = tmp_path.parent / f"{tmp_path.name}-init-work2"
        run_init(tmp_path / "profiles", tmp_path / "state", work_root=work_root)
        assert work_root.is_dir()

    def test_default_job_slot_is_outside_home(self, tmp_path: Path) -> None:
        """The no-argument path is the default; inside $HOME it blocks a fresh install."""
        profile_dir = tmp_path / "profiles"
        run_init(profile_dir, tmp_path / "state")
        data = json.loads((profile_dir / "example.json").read_text(encoding="utf-8"))
        written_place = Path(data["work_root"]).expanduser()
        assert not written_place.is_relative_to(Path.home()), written_place


class TestDeploymentSample:
    def test_sample_job_slot_is_outside_home(self) -> None:
        """Installs that copy the sample profile must honour the same contract."""
        sample = Path(__file__).resolve().parents[2] / "profiles" / "example.example.json"
        written_place = Path(json.loads(sample.read_text(encoding="utf-8"))["work_root"]).expanduser()
        assert not written_place.is_relative_to(Path.home()), written_place
