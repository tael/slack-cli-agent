#!/bin/bash
# Prints the directory installed bots read their profiles from.
#
#   tools/profile-dir.sh
#
# Resolved by config/paths.py so the shell tools and the bot never disagree on it.
REPO="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from slack_cli_agent.config.paths import default_profile_write_dir; print(default_profile_write_dir())' "$REPO/src"
