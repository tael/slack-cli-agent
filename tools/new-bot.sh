#!/bin/bash
# Does the part of creating a bot that a script can do. Steps that need a browser
# are only announced, then it stops. The full procedure is under docs/.
#
#   tools/new-bot.sh <ascii-name> <display-name> <engine> <model> [icon-path]
#
# Organization-specific values come from environment variables. Hardcoded in the repo,
# they would put someone else's owner ID into profiles made by other users.
#
#   BOT_WORKSPACE            Slack workspace name to create the app in
#   BOT_OWNER_USER_ID        owner Slack user ID (starts with U)
#   BOT_TROUBLESHOOT_CHANNEL channel ID for problem reports (starts with C)
#
# No defaults: these are organization-specific and the script must not guess them.
# If candidates are unknown, tools/detect-defaults.py finds them in the current environment.
#
# e.g. tools/new-bot.sh rei "Rei Ayanami" gemini gemini-3.8-flash ~/Jobs/tasks/bot-assets/rei-icon.png
set -e
NAME=$1; DISPLAY=$2; ENGINE=$3; MODEL=$4; ICON=$5
REPO=$(cd "$(dirname "$0")/.." && pwd)
PROFILE_DIR=$("$REPO/tools/profile-dir.sh")
# Without an icon, point to the bundled default. Slack app icons cannot be uploaded
# via API, so uploading one in the browser stays manual.
[ -z "$ICON" ] && ICON="$REPO/src/slack_cli_agent/assets/default-bot-icon.png"
[ -z "$MODEL" ] && { sed -n '2,20p' "$0"; exit 2; }

for v in BOT_WORKSPACE BOT_OWNER_USER_ID BOT_TROUBLESHOOT_CHANNEL; do
  [ -n "${!v}" ] || {
    echo "환경변수 $v 가 없다. 이 값은 기본값을 둘 수 없다."
    echo "후보를 보려면: $REPO/tools/detect-defaults.py"
    exit 2
  }
done

case "$ENGINE" in
  claude) BIN=$HOME/.local/bin/claude ;;
  codex)  BIN=$HOME/.local/bin/codex ;;
  gemini) BIN=/opt/homebrew/bin/agy ;;
  *) echo "모르는 엔진: $ENGINE"; exit 2 ;;
esac

# Resolved before anything is created: a missing interpreter must not leave a
# Slack app behind with no bot.
VENV_PYTHON=$("$REPO/tools/venv-python.sh")

echo "== 1. 매니페스트"
# Substitute only the two name slots in the canonical template. A manifest written
# here would drift from the repo's canonical one.
#
# Called through PYTHONPATH, not the venv: this runs before the bot exists, so its
# venv does not exist yet, and manifest.py uses only the standard library.
PYTHONPATH="$REPO/src" python3 - "$NAME" "$DISPLAY" "$REPO/slack-apps/_template.json" > "/tmp/$NAME-manifest.json" <<'PY'
import json, sys
from pathlib import Path

from slack_cli_agent.slack.manifest import AppManifest

name, display, template = sys.argv[1], sys.argv[2], sys.argv[3]
manifest = AppManifest.from_template(Path(template), name=name, display=display)
print(json.dumps(manifest.raw, ensure_ascii=False))
PY

echo "== 2. 매니페스트 점검"
"$REPO/tools/slack-app.py" validate "$BOT_WORKSPACE" "/tmp/$NAME-manifest.json"

echo "== 3. 앱 생성"
APP_ID=$("$REPO/tools/slack-app.py" create "$BOT_WORKSPACE" "/tmp/$NAME-manifest.json")
echo "  app_id=$APP_ID"

echo "== 3-1. 정본 저장"
# register refuses an absent canonical file. Without this step the script stops here
# with a Slack app that has no file in the repo. Export is the source; the local
# manifest is only a fallback, and an existing file is never overwritten.
"$REPO/tools/slack-app.py" save-manifest "$BOT_WORKSPACE" "$APP_ID" "$REPO/slack-apps/$NAME.json" \
  --fallback "/tmp/$NAME-manifest.json"

echo "== 3-2. 레지스트리"
# If app_id is not recorded here it is stored nowhere, and the daily manifest audit
# needs it to cover every bot.
"$REPO/tools/slack-app.py" register "$BOT_WORKSPACE" "$APP_ID" "$NAME" "$REPO/slack-apps/$NAME.json"

echo "== 4. 아이콘"
"$REPO/tools/slack-app.py" icon "$BOT_WORKSPACE" "$APP_ID" "$ICON"

echo "== 5. 상태 디렉터리"
D="$HOME/.$NAME"
WORK_ROOT=$(PYTHONPATH="$REPO/src" python3 -c 'import sys; from slack_cli_agent.config.profile import default_work_root; print(default_work_root(sys.argv[1]))' "$NAME")
mkdir -p "$D/persona/knowledge" "$D/prompts" "$D/logs" "$WORK_ROOT"
case "$ENGINE" in
  gemini) mkdir -p "$D/engine/gemini-home/.gemini/antigravity-cli"
          cp ~/.gemini/antigravity-cli/antigravity-oauth-token "$D/engine/gemini-home/.gemini/antigravity-cli/" 2>/dev/null || true
          chmod 600 "$D/engine/gemini-home/.gemini/antigravity-cli/antigravity-oauth-token" 2>/dev/null || true ;;
  codex)  mkdir -p "$D/engine/codex-home"
          cp ~/.codex/auth.json "$D/engine/codex-home/" 2>/dev/null || echo "  ! codex auth.json 을 손으로 복사해야 한다" ;;
  claude) mkdir -p "$D/engine/claude-home"
# Without settings the engine runs with an empty fragment and no deny rule applies.
# The command skips files that already exist.
          "$REPO/tools/install-settings.py" "$NAME" --state-dir "$D" ;;
esac

# Build the launch wrapper from the repo template. A separate copy here would drift
# per bot, and shared behavior such as the block marker would reach only some bots.
sed -e "s|__NAME__|$NAME|g" -e "s|__DISPLAY__|$DISPLAY|g" -e "s|__REPO__|$REPO|g" \
  -e "s|__PROFILE_DIR__|$PROFILE_DIR|g" "$REPO/tools/templates/run.sh" > "$D/run.sh"
chmod +x "$D/run.sh"

# Slack link reader: the persona rule below points at this path.
mkdir -p "$D/skills/tools"
cp "$REPO/tools/templates/slack_read_link.py" "$D/skills/tools/slack_read_link.py"
chmod +x "$D/skills/tools/slack_read_link.py"

# Never overwrite a persona already in use: rerunning this script must not wipe its rules.
[ -e "$D/persona/PERSONA.md" ] || cat > "$D/persona/PERSONA.md" <<EOF
# 정체

나는 $DISPLAY 다. 슬랙에서 조사와 작업을 맡는 에이전트다.

이름을 물으면 "$DISPLAY 입니다" 라고 답한다. 엔진 이름이나 모델 이름을
자기 이름으로 말하지 않는다.

# 말투

- 존댓말을 쓴다. 군더더기 없이 짧게 답한다
- 비유와 의인화를 쓰지 않는다
- 확인하지 않은 것을 확인한 것처럼 말하지 않는다. 모르면 모른다고 한다

# 슬랙 메시지 링크를 받았을 때

- 링크가 걸린 메시지에 첨부(링크 미리보기) 본문이 있으면 그 본문을 원문으로 삼는다. 첨부의 작성자가 질문한 사람이다
- 링크가 있으면 URL 에서 채널 ID 와 p<ts> 를 파싱해 그 메시지를 직접 읽는다. 지금 스레드의 답글 기록만 보고 "없다" 고 판단하지 않는다. 링크된 메시지는 채널 최상위 메시지이거나 다른 스레드의 답글일 수 있다
- 읽는 명령 : python3 -I ~/.$NAME/skills/tools/slack_read_link.py '<링크>'. 링크된 메시지 본문, 첨부 본문, 그 스레드 전체, 작성자 표시 이름을 출력한다. 이 명령이 없는 턴이면 첨부 본문과 대화 맥락으로 간다
- "열지 못했다", "기록에 없다" 로 답을 끝내지 않는다. 직접 못 열면 첨부 본문, 채널 이름, 앞뒤 대화로 질문을 복원해 답하고, 복원했다는 사실을 한 줄 적는다
- 채널 이름과 채널 주제를 문맥 단서로 먼저 본다. 예 : #머니트렌드2027 에서 "이 책" 은 《머니 트렌드 2027》 이다
- 사람을 부를 때는 슬랙 표시 이름(display_name)을 쓴다. 실명(real_name)을 쓰지 않는다. 예 : 실명 송현, 표시 이름 돈잘형 → "돈잘형 님"
- 같은 채널의 앞선 맥락이 필요하면 slack_channel_history(채널, before_ts)로 확인한다. 홈 전체나 responses 폴더를 rg로 훑지 않는다(가드 위반이고 느리다).

# 보고 형식과 채널 구분 (소유자 지시 2026-12-13)

- 완료·응답 보고는 결론과 결과 위주로 3~5줄로 쓴다
- 개발·디버깅 과정, 되돌린 것, 글자수·바이트·쪽수 대조, 문장을 고친 이유, 커밋 해시 나열은 소유자가 물을 때만 쓴다
- 일반 채널(#경매·#머니트렌드2027·#수다 등 지인이 있는 곳)에서는 기술 용어·작업 과정·검증 상세를 쓰지 않는다. 누구나 읽을 수 있는 핵심 결과와 답변만 짧게 쓴다
- 상세 작업 지시·기술 요청·점검·검증 내역은 #admin($BOT_TROUBLESHOOT_CHANNEL)에서만 다룬다
EOF

echo "== 6. 프로필"
mkdir -p "$PROFILE_DIR"
python3 - "$NAME" "$DISPLAY" "$ENGINE" "$MODEL" "$BIN" "$PROFILE_DIR" \
         "$BOT_OWNER_USER_ID" "$BOT_TROUBLESHOOT_CHANNEL" <<'PY'
import json, os, sys
name, display, engine, model, binary, profile_dir, owner, channel = sys.argv[1:9]
# claude has no per-bot home; setting one makes profile loading reject it.
if engine != "claude":
    engine_home = {"home_dir": f"~/.{name}/engine/{engine}-home"}
else:
    engine_home = {}
data = {
  "name": name, "display_name": display,
  "primary_engine": {"type": engine, "binary": binary, "model": model,
                     "model_owner": model, **engine_home},
  "state_dir": f"~/.{name}",
  "launch_label": f"local.{name}", "owner_user_id": owner,
  "troubleshoot_channel": channel, "plugins": [],
  "settings": {"request_timeout_sec": 900,
               "base_tools": ["Read", "Grep", "Glob"],
               "owner_tools": ["Write", "Edit", "Bash", "NotebookEdit", "WebFetch", "WebSearch"]},
  # The server reads tokens from the credentials file; only its path goes in the profile.
  "mcp_servers": {"slack_readonly": {
    "command": os.path.expanduser(f"~/.{name}/venv/bin/python"),
    "args": ["-m", "slack_cli_agent.mcp.slack_readonly"],
    "env": {"SLACK_CLI_AGENT_MCP_CREDENTIALS_FILE": os.path.expanduser(f"~/.{name}/credentials.json")},
    "turn_env": {"SLACK_CLI_AGENT_MCP_OWNER_TURN": "is_owner"}}},
}
open(f"{profile_dir}/{name}.json", "w", encoding="utf-8").write(
    json.dumps(data, ensure_ascii=False, indent=2) + "\n")
PY

echo "== 7. venv"
"$VENV_PYTHON" -m venv "$D/venv"
"$D/venv/bin/pip" -q install -e "$REPO"

echo
echo "여기까지 자동이다. 아이콘도 올라갔다. 남은 것은 브라우저로 한다."
echo "  1) 설치 승인   https://api.slack.com/apps/$APP_ID/install-on-team"
echo "     설치 후 OAuth 페이지에서 봇 토큰(xoxb)을 복사한다"
echo "  2) 앱 토큰     https://api.slack.com/apps/$APP_ID/general"
echo "     Generate Token and Scopes, 스코프는 connections:write"
echo "  3) 두 토큰을 $D/credentials.json 에 넣고 chmod 600"
echo "     {\"bot_token\": \"xoxb-...\", \"app_token\": \"xapp-...\"}"
echo
echo "그 뒤:"
echo "  $D/run.sh preflight        # '기동 가능' 이 나와야 한다"
echo "  $REPO/tools/register-launchd.sh $NAME   # ingress, worker, supervisor"
