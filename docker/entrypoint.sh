#!/bin/sh
set -eu
mkdir -p "$AGENT_DATA"/tasks "$AGENT_DATA"/logs "$AGENT_DATA"/review "$AGENT_DATA"/worktrees
python3 /app/dashboard.py "${AGENT_DASH_PORT:-8765}" >> "$AGENT_DATA/logs/dashboard.log" 2>&1 &
dash_pid=$!
trap 'kill "$dash_pid" 2>/dev/null || true; wait "$dash_pid" 2>/dev/null || true' TERM INT
exec env -u AGENT_DASH_PIN bash /app/queue.sh --serve "${AGENT_PARALLEL:-3}" "${AGENT_DEFAULT_MODEL:-auto}"
