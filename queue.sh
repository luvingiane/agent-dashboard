#!/usr/bin/env bash
# Run the tasks in gemini/tasks/*.md that have no "FATTO <n>" in
# gemini/STATO.md yet. The list is read again (pending.py) every time a task
# ends and every 60 s, so new tasks, priorities, corrections and discarded
# tasks sent back (once) are picked up without a new queue.
# Slots: tasks on API models (agent.py) run PAR at a time, PAR = "parallel"
# in the dashboard settings (read again on every pass; the PAR argument is
# only the fallback). Tasks on a subscription CLI (cli:codex, cli-run.sh) do
# not use those slots: each CLI runs one task at a time, whenever it is free.
# API models on a repo (executor "api:<model>", or an API model on a task with
# a folder in task-workdirs.json) run through cli-run.sh (CLI "api": branch,
# contract, checks, commit): one at a time, and inside the API slots.
# Exits when nothing is left. Per-task output in gemini/logs/<task>.out.
#   tools/helper-agent/queue.sh [PAR] [MODEL]
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# data folder: $AGENT_DATA, else gemini/ of this project (tools/helper-agent
# layout), else ./agents (standalone agent-dashboard repo)
case "$HERE" in */tools/helper-agent) dflt=$(cd "$HERE/../.." && pwd)/gemini ;; *) dflt=$PWD/agents ;; esac
G=${AGENT_DATA:-$dflt}
export AGENT_DATA=$G
SERVE=${QUEUE_SERVE:-0}
if [ "${1:-}" = --serve ]; then
	SERVE=1; PAR_ARG=${2:-2}; MODEL=${3:-auto}
else
	PAR_ARG=${1:-2}; MODEL=${2:-auto}
fi
mkdir -p "$G/logs" "$G/tasks"
# the live web page of the agents' work on the LAN (port 8765), if not up.
# With --serve the container's entrypoint starts it: two starts raced for the port
if [ "$SERVE" != 1 ] && ! ss -ltn 2>/dev/null | grep -q ":8765 "; then
	AGENT_DATA=$G AGENT_DASH_HOST=0.0.0.0 \
	setsid nohup python3 "$HERE/dashboard.py" 8765 \
		> "$G/logs/dashboard.log" 2>&1 < /dev/null &
fi
unset AGENT_DASH_PIN	# only the dashboard needs it, not the agents started below
touch "$G/STATO.md"

# API slots from the dashboard settings, else the argument
par() {
	python3 -c 'import json,sys
try:
 v=json.load(open(sys.argv[1])).get("parallel",sys.argv[2])
 if str(v)=="max":
  import urllib.request
  models=json.load(urllib.request.urlopen("http://127.0.0.1:8765/api/models",timeout=5))["models"]
  v=sum(1 for x in models if x.get("kind")=="API" and x.get("state")=="disponibile") or 6
 print(max(1,min(16,int(v))))
except Exception: print(sys.argv[2])' "$G/settings.json" "$PAR_ARG"
}
# executor (gemini/task-models.json) and step limit (gemini/task-steps.json)
# of task <n>, set in the dashboard. A subscription CLI stopped by usage limits
# (gemini/cli-limits.json, written by cli-run.sh) is replaced by the first free
# one of the "fallback" list in the settings (default codex, claude); if all
# are limited the executor is "wait" and the task waits. A CLI over its local
# token cap (dashboard settings, last 7 days) counts as limited too.
task_opts() {
	python3 -c 'import json,sys,time
def j(p):
    try: return json.load(open(p))
    except Exception: return {}
g, n = sys.argv[1], sys.argv[2]
m = j(g + "/task-models.json").get(n) or "-"
if m.startswith("cli:"):
    m = ":".join(m.split(":")[:2])	# cli:codex:<model> -> cli:codex (cli-run.sh reads the model itself)
lim = {k: v for k, v in j(g + "/cli-limits.json").items() if v > time.time()}
# plan usage read by the dashboard from codexbar (cli-quota.json, fresh = last 30 min): a plan at 100% is at its limit
for k, q in j(g + "/cli-quota.json").items():
    if time.time() - q.get("at", 0) < 1800 and any(w.get("pct", 0) >= 100 for w in q.get("windows", [])):
        lim["cli:" + k] = 1
if m.startswith("cli:") and m not in lim:
    # local cap from the dashboard (settings cli_limits {"codex": {"tokens": N, "percent": P}}):
    # tokens used in the last 7 days, from the task chats (logs/*.jsonl); no data = allowed
    import glob, os
    cap = (j(g + "/settings.json").get("cli_limits") or {}).get(m[4:]) or {}
    top = int(cap.get("tokens") or 0)
    if top and int(cap.get("percent") or 0):
        top = top * int(cap["percent"]) // 100
    if top:
        used, week = 0, time.time() - 7 * 86400
        for p in glob.glob(g + "/logs/*.jsonl"):
            if os.path.getmtime(p) < week:
                continue
            for l in open(p, errors="replace"):
                try:
                    e = json.loads(l)
                except ValueError:
                    continue
                if str(e.get("model", "")).startswith(m) and isinstance(e.get("usage"), dict):
                    used += int(e["usage"].get("total_tokens") or 0)
        if used >= top:
            lim[m] = 1
if m in lim:
    fb = j(g + "/settings.json").get("fallback") or ["cli:codex", "cli:claude"]
    m = next((x for x in fb if x.startswith("cli:") and x not in lim), "wait")
# third field: 1 = the task has a workdir (repo task). A subscription CLI can
# only run repo tasks (cli-run.sh refuses without a workdir): without one the
# executor falls back to the default model, so the task stays on the API
wd = bool(j(g + "/task-workdirs.json").get(n))
if m.startswith("cli:") and not wd:
    m = "-"
print(m, int(j(g + "/task-steps.json").get(n, 25)), 1 if wd else 0)' "$G" "$1"
}

# how many tasks one subscription CLI runs at a time: settings "cli" ->
# <name> -> "parallel" (default 1). The slot is the executor as assigned
# (cli:vibe@host is its own slot); the setting is read by CLI name.
cli_par() {
	python3 -c 'import json,sys
try:
 n=sys.argv[2][4:].split("@")[0]
 print(max(1,min(8,int((json.load(open(sys.argv[1])).get("cli") or {}).get(n,{}).get("parallel",1)))))
except Exception: print(1)' "$G/settings.json" "$1"
}

# tasks already started by this queue, as name@mtime of the task file:
# a task that ended without FATTO is not retried in the same run, unless
# its file changed (owner's correction, Riprova, rework of a discarded report)
tried=" "
declare -A kind		# pid of a task started here -> "api" or "cli:<name>"
# how many tasks of one kind are running ("all" = any kind)
count() {
	local c=0 p live=" $(jobs -rp | tr '\n' ' ') "
	for p in "${!kind[@]}"; do
		case "$live" in *" $p "*) ;; *) unset "kind[$p]"; continue ;; esac
		[ "$1" = all ] || [ "${kind[$p]}" = "$1" ] && c=$((c + 1))
	done
	echo "$c"
}

# tasks of one kind running on this PC, from any queue (API slots are shared
# with older queues); anchored on the start of the command line so a shell
# that only quotes these names does not count
busy() {
	case "$1" in
	api) pgrep -fc '^python3 \S*agent\.py ' ;;
	cli:*) pgrep -fc "^bash \\S*cli-run\\.sh \\S+ ${1#cli:}([@ ]| )" ;;
	esac
}

# tasks to start again in this run: relaunched by the watchdog, or handed
# over from the API to a CLI (.requeue, written when a task ends with rc 3)
requeue() {
	for rf in "$G/logs/.watchdog-restart" "$G/logs/.requeue"; do
		[ -f "$rf" ] || continue
		mv -f "$rf" "$rf.read" 2>/dev/null || continue
		while read -r wname; do
			[ -n "$wname" ] || continue
			wt="$G/tasks/$wname.md"
			[ -f "$wt" ] || continue
			wkey="$wname@$(stat -c %y "$wt" 2>/dev/null | tr -dc 0-9)"
			tried="${tried/ $wkey / }"
			case "$rf" in *.requeue) echo "$(date +%T) queue: rilancio $wname sulla CLI" ;; *) echo "$(date +%T) watchdog: rilancio $wname" ;; esac
		done < "$rf.read"
		rm -f "$rf.read"
	done
}

echo "$(date +%T) queue: start (API in parallelo: $(par); CLI: una per CLI quando è libera)"
while :; do
	requeue
	started=1 waiting=0 blocked=0
	while [ "$started" = 1 ]; do
		started=0
		for t in $(python3 "$HERE/pending.py" "$G"); do
			name=$(basename "$t" .md)
			# parked by the watchdog (task 228): skip while the park is fresh
			pf="$G/logs/$name.parked"
			if [ -f "$pf" ]; then
				pts=$(cat "$pf" 2>/dev/null); pts=${pts%%.*}; now=$(date +%s)	# strip the fractional part (watchdog writes a float)
				case "$pts" in ''|*[!0-9]*) pts=0 ;; esac
				[ $((now - pts)) -lt "${WATCHDOG_PARK_TTL:-7200}" ] && continue
			fi
			key="$name@$(stat -c %y "$t" 2>/dev/null | tr -dc 0-9)"
			case "$tried" in *" $key "*) continue ;; esac
			n=${name%%[!0-9]*}
			read -r m st repo <<< "$(task_opts "$n")"
			[ "$m" = - ] && m=$MODEL
			[ "$m" = wait ] && { waiting=1; continue; }	# every subscription CLI is at its usage limit
			case "$m" in
			cli:*) [ "$(busy "$m")" -lt "$(cli_par "$m")" ] || { blocked=1; continue; }
				k=$m; cmd=(bash "$HERE/cli-run.sh" "$t" "${m#cli:}" "$G") ;;
			api:* )
                [ "$repo" = 1 ] || { echo "api:<modello> richiede task-workdirs.json"; continue; }
                [ "$(busy cli:api)" -eq 0 ] && [ "$(busy api)" -lt "$(par)" ] || { blocked=1; continue; }
                k=cli:api; cmd=(bash "$HERE/cli-run.sh" "$t" api "$G" "${m#api:}") ;;
            *)
                if [ "$repo" = 1 ]; then
                    [ "$(busy cli:api)" -eq 0 ] && [ "$(busy api)" -lt "$(par)" ] || { blocked=1; continue; }
                    tr=$(python3 "$HERE/team.py" "$G"); team=${tr#team }
                    case "$tr" in team\ *) ;; *) team="" ;; esac
                    k=cli:api; cmd=(env AGENT_TEAM="$team" bash "$HERE/cli-run.sh" "$t" api "$G" "$m")
                else
                    [ "$(busy api)" -lt "$(par)" ] || { blocked=1; continue; }
                    k=api; cmd=(python3 "$HERE/agent.py" "$t" --model "$m" --max-steps "$st")
                fi ;;
			esac
			tried="$tried$key "
			echo "$(date +%T) start $name ($m)"
			( "${cmd[@]}" > "$G/logs/$name.out" 2>&1; rc=$?; echo "$(date +%T) end $name rc=$rc"
			  # rc 3 from agent.py = handed over to a subscription CLI: ask the
			  # queue to start it there now (its file did not change, so it
			  # would stay in `tried` and never run)
			  if [ "$rc" = 3 ] && tail -c 600 "$G/logs/$name.out" | grep -q "fallback API->CLI"; then
				echo "$name" >> "$G/logs/.requeue"
			  fi ) &
			kind[$!]=$k
			started=1
			break
		done
	done
	# stay alive while tasks wait for a usage-limit reset or for a slot held
	# by another queue's task
	[ "$(count all)" -gt 0 ] || [ "$waiting" = 1 ] || [ "$blocked" = 1 ] || {
		# a task that ended at once with a handoff left its name here
		[ -f "$G/logs/.requeue" ] && continue
		[ "$SERVE" = 1 ] || break
		sleep "${QUEUE_POLL:-15}"
		if [ "$SERVE" = 1 ]; then
			for pause_file in "$G"/logs/*.remote-paused; do
				[ -e "$pause_file" ] || continue
				paused_name=${pause_file##*/}; paused_name=${paused_name%.remote-paused}
				paused_task="$G/tasks/$paused_name.md"
				[ -f "$paused_task" ] || continue
				# the client is off or refuses: try again every QUEUE_PAUSE_RETRY
				# seconds, not at every poll (cli-run.sh rewrites the file at each
				# failed try, so its age is the time since the last one)
				[ $(( $(date +%s) - $(stat -c %Y "$pause_file" 2>/dev/null || echo 0) )) -ge "${QUEUE_PAUSE_RETRY:-300}" ] || continue
				paused_key="$paused_name@$(stat -c %y "$paused_task" 2>/dev/null | tr -dc 0-9)"
				tried="${tried/ $paused_key / }"
			done
		fi
		continue
	}
	# wake when a task ends, or after 60 s to look for new tasks and settings
	sleep "${QUEUE_POLL:-60}" & sp=$!
	wait -n
	kill "$sp" 2>/dev/null; wait "$sp" 2>/dev/null
	# watchdog (task 228): relaunch stuck tasks (dead process without FATTO,
	# or alive but no writes for WATCHDOG_STALE seconds), park after WATCHDOG_MAX
	if [ -f "$HERE/watchdog.py" ]; then
		python3 "$HERE/watchdog.py" "$G" >> "$G/logs/watchdog.log" 2>&1 || true
	fi
done
echo "$(date +%T) queue: all done"
grep -h "^\[" "$G"/logs/*.out 2>/dev/null | tail -20
