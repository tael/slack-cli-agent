"""Check that the secondary engine actually answers.

    ~/.<bot>/venv/bin/python tools/fallback-probe.py shinji

Calls the secondary directly without waiting for a fallback switch; read-only, touching neither switch state nor
sessions.

Pitfall: the first call on a fresh engine home can take minutes to initialize, so do not read a short timeout as
failure.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from probe_profiles import profile_dirs

from slack_cli_agent.cli import resolver_for
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.registry import default_registry
from slack_cli_agent.engine.runner import EngineRunner

profile_name = sys.argv[1]
profile = Profile.load(profile_name, profile_dirs())
resolver_for(profile)
spec = profile.fallback_engine
assert spec is not None
settings = RuntimeSettings()
engine = default_registry().create(spec.type, profile, settings)
runner = EngineRunner(settings)
request = EngineRequest(
    prompt="1 더하기 1은? 숫자만 답해라.",
    system_prompt="너는 계산기다. 숫자만 답한다.",
    session_id=None, resume=False, model=None, effort="low",
    workdir=profile.work_root,
)
response = runner.run(engine, request, timeout_sec=600)
print(f"[{profile_name}/2차 {spec.type} {spec.model}] ok={response.ok} "
      f"model={response.model_actual} 본문={response.body.strip()[:120]!r} "
      f"사유={response.failure_reason}")
