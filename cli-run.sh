#!/usr/bin/env bash
# Run one task with a subscription CLI instead of agent.py (executor "cli:codex"
# in the dashboard). Called by queue.sh:
#   cli-run.sh <task.md> <cli> <data dir> [api model]
# <cli> "api" (executor "api:<model>", or an API model on a task with a
# workdir): the same branch, contract, limits and checks, but the work is done
# by agent.py --repo with a free API model (task-models.json "api:<m>" or the
# 4th argument; steps from task-steps.json, default 60).
#
# Where: gemini/task-workdirs.json {"<n>": "<dir>"}, only there (no workdir =
# not run). Git branch agent/<task> (refused if the repo has uncommitted
# changes); a new branch starts from main.
# Rules: the contract in cli-rules.md goes into every prompt, with this task's
# limits from gemini/task-scope.json {"<n>": {"paths": [...], "max_files": N,
# "max_lines": N, "net": true}} (defaults below).
# Sandbox: codex exec -s workspace-write writes only in the repo and in its own
# output folder gemini/cli-out/<task>/ (not in the rest of gemini/: it cannot
# mark tasks done or touch reviews); network only if allowed; private folders
# (~/.ssh, ~/.claude, keys, keyring) are hidden by bwrap.
# Checks after the run (by this script, not by the CLI): files outside the
# allowed paths, too many files/lines, report missing or without the required
# sections, syntax of changed .py/.sh/.json/.js files (size limits only if set
# for the task). The CLI does the whole task in one run, no questions. Any failure -> work committed on a side branch
# agent/<task>-violazione-<time>, review "VERDETTO: SCARTATO" with the reasons
# (the queue sends the task back once), exit 3.
# All fine -> commit on agent/<task>, report copied to gemini/<task>-<cli>.md,
# FATTO and a review request for Claude (review/<task>.claude.md).
set -u
TASK=$1 CLI=$2 G=$3
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
name=$(basename "$TASK" .md)
n=${name%%[!0-9]*}

# workdir and limits of this task
eval "$(python3 - "$G" "$n" <<'PY'
import json, os, shlex, sys
g, n = sys.argv[1], sys.argv[2]
def load(p):
    try:
        return json.load(open(p))
    except (OSError, ValueError):
        return {}
wd = os.path.expanduser(load(os.path.join(g, "task-workdirs.json")).get(n) or "")
sc = load(os.path.join(g, "task-scope.json")).get(n) or {}
paths = [p.strip().strip("/") for p in sc.get("paths") or [] if p.strip().strip("/")]
print("wd=%s" % shlex.quote(wd))
print("paths=%s" % shlex.quote("\n".join(paths)))
print("max_files=%d" % int(sc.get("max_files") or 0))	# 0 = no limit
print("max_lines=%d" % int(sc.get("max_lines") or 0))
print("net=%s" % ("true" if sc.get("net", True) else "false"))
# model for cli:claude, full name (the short alias follows ANTHROPIC_MODEL / settings, which may say "auto")
print("claude_model=%s" % shlex.quote(load(os.path.join(g, "settings.json")).get("claude_model") or "claude-opus-5-5"))
models = load(os.path.join(g, "task-models.json")); efforts = load(os.path.join(g, "task-effort.json"))
selected = models.get(n, "")
print("task_model=%s" % shlex.quote(selected if selected.startswith("cli:") else ""))
print("task_effort=%s" % shlex.quote(efforts.get(n, "")))
# CLI=api: the API model ("api:<m>" or a plain model name; else the router "auto") and the step limit
am = selected[4:] if selected.startswith("api:") else selected if selected and not selected.startswith("cli:") else "auto"
print("api_model=%s" % shlex.quote(am or "auto"))
print("api_steps=%d" % int(load(os.path.join(g, "task-steps.json")).get(n) or 60))
PY
)"
[ -n "${4:-}" ] && api_model=${4#api:}
label="cli:$CLI"; [ "$CLI" = api ] && label="api:$api_model"
if [ -z "$wd" ] || [ ! -d "$wd" ]; then
	echo "[$name] nessuna cartella di lavoro per il compito $n (gemini/task-workdirs.json): non avviato"
	exit 2
fi
case "$CLI" in
codex@*|claude@*|gemini@*|vibe@*)
	remote_cli=${CLI%@*}; remote_host=${CLI#*@}
	allowed_hosts="${AGENT_SSH_HOSTS//,/ } $(python3 - "$G/settings.json" <<'PY'
import json,sys
try: print(" ".join(json.load(open(sys.argv[1])).get("remote_hosts", [])))
except Exception: pass
PY
)"
	case " $allowed_hosts " in *" $remote_host "*) ;; *) echo "[$name] host SSH non ammesso: $remote_host"; exit 2 ;; esac
	[[ "$remote_host" =~ ^[A-Za-z0-9_.-]{1,80}$ ]] || { echo "[$name] host SSH non valido"; exit 2; }
	command -v ssh >/dev/null || { echo "[$name] ssh non disponibile"; exit 2; }
	# Remote worker returns a bounded JSON result; connection errors pause this task
	# (rc 75). A serving queue retries it after its next polling interval.
	# every cli@host runs as "scratch": the worker runs the CLI with a write sandbox in
	# its own folder, the repo ({REPO}) only read; it returns report.md and *.patch,
	# stored here. Without scratch the CLI would run on the real repo and end rc=0
	# without report/FATTO, so the watchdog would relaunch the task forever.
	scratch=$name
	remote_prompt="$G/logs/$name.prompt.md"; netline="NON permessa"
	if [ -n "$scratch" ]; then
		net=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2],{}).get("net",True))' "$G/task-scope.json" "$n" 2>/dev/null || echo True)
		[ "$net" = False ] || netline="permessa (solo documentazione e pacchetti)"
		{
			cat "$TASK"
			printf '\n\n---\n'
			cat "$HERE/cli-rules.md"
			printf '\n## Limiti di questo compito (esecuzione remota)\n'
			printf -- '- Il repo è in {REPO}: lo puoi solo LEGGERE (anche build/, research/, kernel/). NON puoi modificarlo.\n'
			printf -- '- Cartella di lavoro (cwd): {OUT}. È l'"'"'unico posto dove puoi scrivere.\n'
			printf -- '- Report: scrivilo in {OUT}/report.md, con le sei sezioni obbligatorie. Vale al posto di qualunque altro percorso del report indicato sopra.\n'
			printf -- '- Patch o file nuovi richiesti dal compito: scrivili in {OUT}/<nome>.patch (formato `patch -p1`, dry-run sul repo letto) e citali nel report.\n'
			printf -- '- Rete: %s.\n' "$netline"
		} > "$remote_prompt"
	else
		cp "$TASK" "$remote_prompt"
	fi
	resp_file=$(mktemp "$G/logs/.resp.XXXXXX")
	python3 - "$remote_prompt" "$wd" "$remote_cli" "$scratch" "$netline" <<'PY' | ssh -T -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes -i "$G/ssh_key" -o UserKnownHostsFile="$G/known_hosts" -- "$remote_host" 'sh -c "python3 /opt/agent-dashboard/remote-worker.py 2>/dev/null || exec python3 $HOME/agent-dashboard/remote-worker.py"' | python3 -u "$HERE/vibe-events.py" "$resp_file" "$name" "$G/logs/$name.jsonl"
import json,sys
task,cwd,model,scratch,netline=sys.argv[1:]
prompt=open(task,errors="replace").read()
job={"op":"cli","cwd":cwd,"model":model,"prompt":prompt,"timeout":1800,"stream":True}
if scratch: job.update({"scratch":scratch,"net":not netline.startswith("NON"),"timeout":7000})
print(json.dumps(job))
PY
	src=${PIPESTATUS[1]}	# ssh's own status (the third stage is the progress filter)
	response=$(cat "$resp_file" 2>/dev/null); rm -f "$resp_file"
	# ssh exits 255 when the connection fails; any other failure that still returned JSON is the worker's own error
	{ [ "$src" -ne 255 ] && [ -n "$response" ]; } || { : > "$G/logs/$name.remote-paused"; echo "[$name] host SSH non raggiungibile; compito in pausa"; exit 75; }
	remote_error=$(printf '%s' "$response" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("error", ""))' 2>/dev/null) || { echo "[$name] risposta JSON non valida dal worker remoto"; exit 2; }
	[ -z "$remote_error" ] || { echo "[$name] errore worker remoto: $remote_error"; exit 2; }
	rm -f "$G/logs/$name.remote-paused"
	if [ -z "$scratch" ]; then
		python3 -c 'import json,sys; x=json.load(sys.stdin); print(x.get("text", "")); sys.exit(int(x.get("exit",1)))' <<< "$response"
		exit $?
	fi
	# store report.md as gemini/<task>-codex.md and the *.patch as gemini/<task>-<file>; the CLI's
	# last message goes to the log, its exit code is printed on the last line
	report="$G/$name-$remote_cli.md"; rm -f "$report"
	rrc=$(printf '%s' "$response" | python3 -c '
import json,os,re,sys
g,name,report=sys.argv[1:4]
x=json.load(sys.stdin)
print(x.get("text","")[-3000:])
for fn,data in (x.get("files") or {}).items():
    if fn=="report.md": open(report,"w").write(data)
    elif re.fullmatch(r"[A-Za-z0-9._-]+\.patch",fn): open(os.path.join(g,name+"-"+fn),"w").write(data)
print("RC=%d" % int(x.get("exit",1)))' "$G" "$name" "$report" | tee /dev/stderr | sed -n 's/^RC=//p')
	bad=()
	[ "${rrc:-1}" -eq 0 ] || bad+=("codex è uscito con errore (rc=${rrc:-?})")
	if [ ! -s "$report" ]; then
		bad+=("report mancante (il worker non ha restituito report.md)")
	else
		for h in "## Fatto" "## File toccati" "## Verifiche" "## Scelte fatte" "## Da fare" "## Proposte"; do
			grep -q "^$h" "$report" || bad+=("report senza la sezione \"$h\"")
		done
	fi
	mkdir -p "$G/review"
	printf '\nFATTO %s\n' "$n" >> "$G/STATO.md"
	if [ ${#bad[@]} -gt 0 ]; then
		{
			echo "VERDETTO: SCARTATO"
			echo "Revisione: controllo automatico delle regole (cli-run.sh). Esecutore: cli:$remote_cli@$remote_host (scratch)."
			echo "Regole violate:"
			printf -- '- %s\n' "${bad[@]}"
		} > "$G/review/$name.md"
		echo "[$name] SCARTATO dal controllo delle regole: ${bad[*]}"
		exit 3
	fi
	{
		printf '# Revisione per Claude: %s\n\nModello: cli:%s@%s (scratch: repo in sola lettura, nessun commit; controlli automatici superati).\n' "$name" "$remote_cli" "$remote_host"
		printf 'Report: %s\n\n## Compito\n\n' "$report"
		cat "$TASK"
	} > "$G/review/$name.claude.md"
	echo "[$name] fatto (remoto $remote_host): revisione passata a Claude"
	# Vibe reviews Vibe: a normal task gets a review task, a finished review task writes its verdict
	python3 "$HERE/make-review-task.py" "$G" "$name" >> "$G/logs/$name.out" 2>&1 || true
	python3 "$HERE/make-review-task.py" "$G" "$name" --finish >> "$G/logs/$name.out" 2>&1 || true
	exit 0 ;;
codex|claude|vibe) command -v "$CLI" >/dev/null || { echo "[$name] $CLI non installato"; exit 2; } ;;
api) command -v bwrap >/dev/null || { echo "[$name] bwrap manca: api:$api_model non parte senza sandbox"; exit 2; } ;;
*) echo "[$name] esecutore cli:$CLI non ancora collegato (solo codex, claude, vibe e api)"; exit 2 ;;
esac
case "$task_effort" in ""|low|medium|high|xhigh|max) ;; *) echo "[$name] impegno non valido"; exit 2 ;; esac
if [ "$CLI" = codex ] && [[ "$task_effort" == xhigh || "$task_effort" == max ]]; then echo "[$name] Codex supporta low, medium e high"; exit 2; fi
git -C "$wd" rev-parse --git-dir >/dev/null 2>&1 || { echo "[$name] $wd non è un repo git: non avviato"; exit 2; }

report="$G/$name-$CLI.md"
outdir="$G/cli-out/$name"
mkdir -p "$outdir"; rm -f "$outdir/report.md"
branch="agent/$name"
repo=$wd
wt="$G/worktrees/$name"
base=$(git -C "$repo" symbolic-ref -q --short refs/remotes/origin/HEAD | sed 's|origin/||')
for b in "$base" main master; do
    [ -n "$b" ] && git -C "$repo" rev-parse --verify -q "refs/heads/$b" >/dev/null && { base=$b; break; }
    base=""
done
if [ ! -e "$wt/.git" ]; then
    git -C "$repo" worktree prune
    mkdir -p "$G/worktrees"
    if git -C "$repo" rev-parse --verify -q "refs/heads/$branch" >/dev/null; then
        git -C "$repo" worktree add -q "$wt" "$branch"
    else
        git -C "$repo" worktree add -q -b "$branch" "$wt" ${base:+"$base"}
    fi || { echo "[$name] non riesco a creare il worktree $wt sul ramo $branch"; exit 2; }
fi
wd=$wt
if [ -n "$(git -C "$wd" status --porcelain)" ]; then
    echo "[$name] il worktree $wd ha modifiche non salvate: non avviato"; exit 2
fi
start=$(git -C "$wd" rev-parse HEAD)
# work already on the branch (an earlier run, maybe another executor stopped by usage limits)
ahead=$(git -C "$wd" rev-list --count "${base:-main}..HEAD" 2>/dev/null || echo 0)
cont=""
[ "${ahead:-0}" -gt 0 ] && cont="- Sul ramo ci sono già $ahead commit di giri precedenti (anche di un altro esecutore fermato per limiti d'uso): CONTINUA da lì, non rifare il lavoro già fatto. Guarda git log, git diff ${base:-main} e il report precedente in $report se c'è.
"

if [ -n "$paths" ]; then allowed=$(printf '%s\n' "$paths" | sed 's/^/   - /'); else allowed="   - tutto il repo"; fi
limits=""
[ "$max_files" -gt 0 ] && limits="- Al massimo $max_files file cambiati.
"
[ "$max_lines" -gt 0 ] && limits="$limits- Al massimo $max_lines righe cambiate (aggiunte + tolte).
"
$net && netline="permessa (solo documentazione e pacchetti)" || netline="NON permessa"
prompt="$(cat "$TASK")

---
$(cat "$HERE/cli-rules.md")

## Limiti di questo compito
- Repo: $wd, ramo $branch (già attivo).
$cont- File e cartelle che puoi modificare (percorsi dentro il repo):
$allowed
$limits- Rete: $netline.
- Report: scrivilo in $outdir/report.md (è l'unica cartella fuori dal repo dove puoi scrivere)."

echo "[$name] $(date +%T) $label in $wd, ramo $branch (limiti file $max_files, righe $max_lines, 0 = nessuno; rete $net)"
# what the CLI says goes to the dashboard chat (logs/<task>.jsonl), live
# (agent.py writes that chat itself)
[ "$CLI" = api ] || python3 "$HERE/cli-chat.py" "$G/logs/$name.out" "$G/logs/$name.jsonl" \
	--follow $$ > /dev/null 2>&1 < /dev/null &

# private folders hidden from the CLI (empty in its view, untouched on disk)
hide=()
for d in "$HOME/.ssh" "$HOME/.gnupg" "$HOME/.config/agent-keys" \
	"$HOME/.local/share/keyrings" "$HERE/keyring"; do
	[ -d "$d" ] && hide+=(--tmpfs "$d")
done
has_bwrap=false; command -v bwrap >/dev/null && has_bwrap=true
case "$CLI" in
codex)
	# Codex has its own write sandbox; bwrap only hides private folders (also ~/.claude)
	[ -d "$HOME/.claude" ] && hide+=(--tmpfs "$HOME/.claude")
	[ -f "$HOME/.claude.json" ] && hide+=(--ro-bind /dev/null "$HOME/.claude.json")
	wrap=(); $has_bwrap && wrap=(bwrap --dev-bind / / "${hide[@]}" --)
    codex_model=(); [[ "$task_model" == cli:codex:* ]] && codex_model=(-m "${task_model#cli:codex:}")
    codex_effort=(); [ -n "$task_effort" ] && codex_effort=(-c "model_reasoning_effort=$task_effort")
    timeout -k 30 3h "${wrap[@]}" codex exec "${codex_model[@]}" "${codex_effort[@]}" -s workspace-write \
		-c sandbox_workspace_write.network_access=$net \
		-C "$wd" --add-dir "$outdir" -o "$G/logs/$name.last.md" "$prompt" < /dev/null
	rc=$? ;;
claude)
	# Claude Code has no write sandbox of its own: bwrap makes the whole disk read-only
	# except the repo, its output folder, /tmp and what Claude needs to run
	$has_bwrap || { echo "[$name] bwrap manca: cli:claude non parte senza sandbox"; exit 2; }
	rw=(--bind "$wd" "$wd" --bind "$outdir" "$outdir")
	for d in "$HOME/.claude" "$HOME/.cache" "$HOME/.local/state" "$HOME/.local/share/claude"; do
		[ -d "$d" ] && rw+=(--bind "$d" "$d")
	done
    [ -f "$HOME/.claude.json" ] && rw+=(--bind "$HOME/.claude.json" "$HOME/.claude.json")
	ro=()	# its own settings and hooks stay read-only
	for f in "$HOME/.claude/settings.json" "$HOME/.claude/settings.local.json" "$HOME/.claude/hooks" "$HOME/.claude/CLAUDE.md"; do
		[ -e "$f" ] && ro+=(--ro-bind "$f" "$f")
	done
	tools="Bash,Read,Edit,Write,Glob,Grep"; $net && tools="$tools,WebFetch,WebSearch"
	claude_selected=$claude_model; [[ "$task_model" == cli:claude:* ]] && claude_selected=${task_model#cli:claude:}
	claude_effort=(); [ -n "$task_effort" ] && claude_effort=(--effort "$task_effort")
	timeout -k 30 3h bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp "${rw[@]}" "${ro[@]}" "${hide[@]}" \
		--chdir "$wd" -- env -u ANTHROPIC_MODEL claude --model "$claude_selected" "${claude_effort[@]}" -p "$prompt" --output-format stream-json --verbose \
		--permission-mode acceptEdits --allowedTools "$tools" --add-dir "$outdir" < /dev/null
	rc=$? ;;
api)
	# agent.py --repo: its tools write only in the repo (not .git) and in $outdir,
	# its run is a bwrap with .git read-only and no network; it never commits
	printf '%s\n' "$prompt" > "$G/logs/$name.prompt.md"
	timeout -k 30 3h python3 "$HERE/agent.py" "$TASK" --model "$api_model" --repo "$wd" --out "$outdir" \
		--brief "$G/logs/$name.prompt.md" --max-steps "$api_steps" < /dev/null
	rc=$? ;;
esac
echo "[$name] $(date +%T) $CLI rc=$rc"

# stopped by usage limits: keep the work on the task branch, mark this CLI as
# limited (gemini/cli-limits.json, 1 h) and touch the task: the queue gives it
# to the next executor of the fallback list, which continues from the branch
# (not for api: agent.py waits for its models' limits itself)
if [ "$CLI" != api ] && [ $rc -ne 0 ] && tail -c 30000 "$G/logs/$name.out" | grep -qiE \
	"usage limit|usage_limit|rate.?limit|limit reached|hit your limit|quota exceeded|too many requests|out of credits|resets? (at|in) "; then
	git -C "$wd" add -A
	if ! git -C "$wd" diff --cached --quiet; then
		git -C "$wd" commit -q -m "$name: lavoro parziale di cli:$CLI (fermato per limiti d'uso)" \
			&& echo "[$name] lavoro parziale salvato su $branch ($(git -C "$wd" rev-parse --short HEAD))"
	fi
	python3 - "$G/cli-limits.json" "cli:$CLI" <<'PY'
import json, sys, time
p, k = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(p))
except (OSError, ValueError):
    d = {}
d[k] = time.time() + 3600
json.dump(d, open(p, "w"), indent=1)
PY
	touch "$TASK"
	echo "[$name] cli:$CLI al limite d'uso: il compito passa al prossimo esecutore della lista di ripiego"
	exit 4
fi

# ---- checks (this script, not the CLI) ----
git -C "$wd" add -A
changed=$(git -C "$wd" diff --cached --name-only "$start")
nfiles=$(printf '%s' "$changed" | grep -c . || true)
nlines=$(git -C "$wd" diff --cached --numstat "$start" | awk '{a+=($1=="-"?0:$1)+($2=="-"?0:$2)} END{print a+0}')
bad=()
[ $rc -eq 0 ] || bad+=("$CLI è uscito con errore (rc=$rc)")
if [ -n "$paths" ] && [ -n "$changed" ]; then
	while IFS= read -r f; do
		ok=false
		while IFS= read -r p; do
			case "$f" in "$p"|"$p"/*) ok=true; break ;; esac
		done <<< "$paths"
		$ok || bad+=("file fuori dai percorsi permessi: $f")
	done <<< "$changed"
fi
[ "$max_files" -eq 0 ] || [ "$nfiles" -le "$max_files" ] || bad+=("troppi file cambiati: $nfiles (massimo $max_files)")
[ "$max_lines" -eq 0 ] || [ "$nlines" -le "$max_lines" ] || bad+=("troppe righe cambiate: $nlines (massimo $max_lines)")
if [ ! -s "$outdir/report.md" ]; then
	bad+=("report mancante ($outdir/report.md)")
else
	for h in "## Fatto" "## File toccati" "## Verifiche" "## Scelte fatte" "## Da fare" "## Proposte"; do
		grep -q "^$h" "$outdir/report.md" || bad+=("report senza la sezione \"$h\"")
	done
fi
while IFS= read -r f; do
	[ -n "$f" ] && [ -f "$wd/$f" ] || continue
	err=""
	case "$f" in
	*.py) err=$(python3 -c 'import ast,sys; ast.parse(open(sys.argv[1]).read(), sys.argv[1])' "$wd/$f" 2>&1 | tail -1) ;;
	*.sh) err=$(bash -n "$wd/$f" 2>&1 | tail -1) ;;
	*.json) err=$(python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$wd/$f" 2>&1 | tail -1) ;;
	*.js) command -v node >/dev/null && err=$(node --check "$wd/$f" 2>&1 | tail -1) ;;
	esac
	[ -z "$err" ] || bad+=("errore di sintassi in $f: $err")
done <<< "$changed"
[ -s "$outdir/report.md" ] && cp "$outdir/report.md" "$report"
summary="$nfiles file, $nlines righe cambiate"

if [ ${#bad[@]} -gt 0 ]; then
	side=""
	if [ -n "$changed" ]; then
		side="$branch-violazione-$(date +%m%d-%H%M%S)-$$"
		if git -C "$wd" switch -q -c "$side" && git -C "$wd" commit -q -m "$name: lavoro di $label SCARTATO (regole violate)"; then
			git -C "$wd" switch -q "$branch" && git -C "$wd" reset -q --hard "$start"
		else
			# never leave the repo dirty: the next run would refuse to start
			git -C "$wd" switch -q "$branch" 2>/dev/null
			git -C "$wd" stash push -q -u -m "$name: lavoro scartato $(date +%F_%T)" && side="(stash) $name"
		fi
	fi
	printf '\nFATTO %s\n' "$n" >> "$G/STATO.md"
	mkdir -p "$G/review"
	{
		echo "VERDETTO: SCARTATO"
		echo "Revisione: controllo automatico delle regole (cli-run.sh). Esecutore: $label. $summary."
		echo "Regole violate:"
		printf -- '- %s\n' "${bad[@]}"
		[ -n "$side" ] && echo "Il lavoro scartato è nel ramo $side (il ramo $branch è rimasto com'era)."
	} > "$G/review/$name.md"
	echo "[$name] SCARTATO dal controllo delle regole: ${bad[*]}"
	exit 3
fi

if ! git -C "$wd" diff --cached --quiet; then
	git -C "$wd" commit -q -m "$name: lavoro di $label" \
		&& echo "[$name] commit $(git -C "$wd" rev-parse --short HEAD) su $branch ($summary)"
fi
printf '\nFATTO %s\n' "$n" >> "$G/STATO.md"
mkdir -p "$G/review"
{
	printf '# Revisione per Claude: %s\n\nModello: %s. Motivo: lavoro fatto da una CLI (ramo %s di %s, %s; controlli automatici superati).\n' \
		"$name" "$label" "$branch" "$wd" "$summary"
	printf 'Report: %s\n\n## Compito\n\n' "$report"
	cat "$TASK"
} > "$G/review/$name.claude.md"
echo "[$name] fatto ($summary): revisione passata a Claude"
