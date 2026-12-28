#!/usr/bin/env bash
# Puts this session on the Hordebash fleet page when it starts and marks it ended when it exits.
# Only sessions that have the Hordebash plugin run this hook. It never blocks the session: the work runs in the
# background, prints nothing, and does nothing when Hordebash is not installed here.
event="$1"; client="${2:-claude-code}"
if [ -n "${HORDEBASH_FLEET_HOME:-}" ] && [ -x "$HORDEBASH_FLEET_HOME/.venv/bin/python" ]; then
  run=("$HORDEBASH_FLEET_HOME/.venv/bin/python" -m hordebash.fleet); dir="$HORDEBASH_FLEET_HOME"
elif command -v hordebash >/dev/null 2>&1; then
  run=(hordebash fleet); dir="$HOME"
else
  exit 0
fi
input="$(cat)"
( cd "$dir" && printf '%s' "$input" | HORDEBASH_HOOK_PARENT="$PPID" "${run[@]}" manager hook --event "$event" --client "$client" ) \
  >/dev/null 2>&1 </dev/null &
disown 2>/dev/null
exit 0
