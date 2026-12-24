#!/bin/sh
# Stands in for the claude CLI; FAKE_DIR tells it what to print and records how it was called.
printf '%s\n' "$@" > "$FAKE_DIR/argv"
env > "$FAKE_DIR/env"
pwd > "$FAKE_DIR/cwd"
echo run >> "$FAKE_DIR/runs"
# shellcheck source=/dev/null
[ -f "$FAKE_DIR/hang" ] && . "$FAKE_DIR/hang"
[ -f "$FAKE_DIR/stderr" ] && cat "$FAKE_DIR/stderr" >&2
[ -f "$FAKE_DIR/stdout" ] && cat "$FAKE_DIR/stdout"
[ -f "$FAKE_DIR/rc" ] && exit "$(cat "$FAKE_DIR/rc")"
exit 0
