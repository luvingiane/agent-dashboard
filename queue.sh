#!/usr/bin/env bash
# Run every task in $AGENT_DATA/tasks/*.md that has no "FATTO <n>" in
# $AGENT_DATA/STATO.md yet, PAR at a time (default 2), with agent.py.
# Exits when all are done; per-task output in $AGENT_DATA/logs/<task>.out.
#   tools/helper-agent/queue.sh [PAR] [MODEL]
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
G=${AGENT_DATA:-$PWD/agents}
export AGENT_DATA=$G
PAR=${1:-2}
MODEL=${2:-auto}
mkdir -p "$G/logs" "$G/tasks"
# the live web page of the agents' work (http://127.0.0.1:8765), if not up
if ! ss -ltn 2>/dev/null | grep -q "127.0.0.1:8765 "; then
	setsid nohup python3 "$HERE/dashboard.py" 8765 \
		> "$G/logs/dashboard.log" 2>&1 < /dev/null &
fi
touch "$G/STATO.md"

done_already() { grep -qx "FATTO $1" "$G/STATO.md"; }

pending=()
for t in "$G"/tasks/*.md; do
	[ -e "$t" ] || continue
	n=$(basename "$t" .md); n=${n%%[!0-9]*}
	done_already "$n" || pending+=("$t")
done
echo "$(date +%T) queue: ${#pending[@]} task(s): ${pending[*]##*/}"

for t in "${pending[@]}"; do
	while [ "$(jobs -rp | wc -l)" -ge "$PAR" ]; do wait -n; done
	name=$(basename "$t" .md)
	# the list was made at start: skip what got done or started meanwhile
	n=${name%%[!0-9]*}
	done_already "$n" && continue
	pgrep -f "[a]gent.py .*tasks/$name.md" >/dev/null && continue
	echo "$(date +%T) start $name"
	( python3 "$HERE/agent.py" "$t" --model "$MODEL" \
		> "$G/logs/$name.out" 2>&1; echo "$(date +%T) end $name rc=$?" ) &
done
wait
echo "$(date +%T) queue: all done"
grep -h "^\[" "$G"/logs/*.out 2>/dev/null | tail -20
