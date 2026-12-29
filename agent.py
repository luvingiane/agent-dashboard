#!/usr/bin/env python3
"""
agent.py: run one task with an LLM (any OpenAI-compatible chat API) as a
tool-using agent.

  agent.py <task.md> [--model auto] [--max-steps 25] [--no-review]
  agent.py <task.md> --repo <dir> --out <dir> [--brief <prompt.md>] [--max-steps 60]

The task file is plain Markdown: what to do and which report to write (as a
backquoted path inside the data folder). Tools given to the model:
list_dir, read_file, grep, write_file, run.
- write_file only writes inside the data folder (AGENT_DATA)
- run executes a shell command inside bubblewrap: whole filesystem read-only
  except the data folder, private /tmp, no network, 120 s timeout.
Repo mode (--repo, started by cli-run.sh for the executor "api:<model>"):
the agent works on a git repo with the same guarantees as the CLIs.
- write_file and edit_file (exact replacement of one piece of text) write only
  inside the repo (canonical paths: no symlink out of it, never .git) and in
  the --out folder (report.md)
- run: bubblewrap with the repo writable, .git read-only, the --out folder
  writable, no network, empty /tmp, clean environment
- the prompt is --brief (task + contract cli-rules.md + limits, written by
  cli-run.sh), else the task file followed by cli-rules.md
- no FATTO, no review, no provenance check: cli-run.sh checks the work and
  commits it (the agent cannot: .git is read-only)
When the model stops calling tools, the runner appends "FATTO <n>" to
<data>/STATO.md (n = number at the start of the task file name); a model
ranked above it then reviews the report (see review()).
Configuration (environment):
  AGENT_WORKDIR  folder the tasks are about (default: current folder)
  AGENT_DATA     data folder: tasks/, logs/, review/, STATO.md, reports
                 (default: $AGENT_WORKDIR/agents)
  AGENT_API_URL  chat completions URL (default http://127.0.0.1:8080/v1/chat/completions)
  AGENT_API_KEY  API key; else AGENT_API_KEY_FILE, keyring, or AGENT_API_KEY_PATH
  AGENT_PROMPT   optional file with project notes added to the system prompt
                 (default: $AGENT_DATA/prompt.md if present)
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import argparse
import requests

HOME = os.path.abspath(os.environ.get("AGENT_HOME", os.path.expanduser("~")))
ROOT = os.path.abspath(os.environ.get("AGENT_WORKDIR", os.getcwd()))
GEMINI = os.path.abspath(os.environ.get("AGENT_DATA", os.path.join(ROOT, "agents")))
API = os.environ.get("AGENT_API_URL", "http://127.0.0.1:8080/v1/chat/completions")
OUT_CAP = int(os.environ.get("AGENT_OUT_CAP", "7000"))	# 2500 cut a 150-line read in half: reports came back full of "to be verified"

SYSTEM = f"""Agent. You work on the project in {ROOT}.
Rules:
- Read with the tools. Never invent values (addresses, hashes, lines, registers). Not found = "not found".
- Write only with write_file inside {GEMINI}/. run: read-only, no network.
- Report: short tables, file:line for every fact, facts kept apart from guesses.
- Small reads: targeted grep, read_file on a few lines.
- End: report written, then a 3-line summary without tools.
What you do not have, by design: no phone, adb, fastboot, lsusb or /dev; no network, web or git clone; no root. Do not look for
them, do not test for them, do not mention it: work from the files. If a step needs one of them, skip it and put one line in the
report under "Da fare". What was read from a phone is already in files: the task says where. Sources are under /workspace."""
_prompt = os.environ.get("AGENT_PROMPT", os.path.join(GEMINI, "prompt.md"))
if os.path.exists(_prompt):
    SYSTEM += "\n\nProject notes:\n" + open(_prompt, errors="replace").read()[:4000]

TOOLS = [
    {"type": "function", "function": {
        "name": "list_dir", "description": "List a directory (names, / for dirs).",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read lines [start, end] (1-based, max 150 lines) of a text file, with line numbers.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "grep",
        "description": "ripgrep: regex search, returns file:line:text (max 60 matches).",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"}, "path": {"type": "string"},
            "glob": {"type": "string", "description": "optional file glob, e.g. *.dtsi"},
            "ignore_case": {"type": "boolean"}},
            "required": ["pattern", "path"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Write (overwrite) a file inside the data folder.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "run",
        "description": "Run a shell command (bash) in a read-only sandbox without network; "
                       "only the data folder is writable. 120 s timeout.",
        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}},
                       "required": ["cmd"]}}},
]


EDIT_TOOL = {"type": "function", "function": {
    "name": "edit_file",
    "description": "Replace one exact piece of text in a file (old must appear exactly once; "
                   "give enough context to make it unique).",
    "parameters": {"type": "object", "properties": {
        "path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
        "required": ["path", "old", "new"]}}}

# repo mode (--repo/--out): set by main()
REPO = None
OUT = None


def expand(p):
    p = os.path.expanduser(p)
    if REPO and not os.path.isabs(p):
        p = os.path.join(REPO, p)	# relative paths are inside the repo
    return os.path.abspath(p)


def inside(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def repo_write_path(p):
    """Canonical target of a write in repo mode: inside the repo (never .git)
    or inside the --out folder; anything else raises PermissionError."""
    rp = os.path.realpath(expand(p))	# symlinks resolved: a link out of the repo is out
    if OUT == REPO or inside(OUT, REPO) or inside(REPO, OUT):
        raise PermissionError("--out deve essere separato dal repo")
    if inside(rp, OUT):
        return rp
    if inside(rp, REPO):
        rel = os.path.relpath(rp, REPO)
        if rel == "." or ".git" in rel.split(os.sep):
            raise PermissionError(".git e la radice del repo non si scrivono")
        return rp
    raise PermissionError(f"si scrive solo dentro {REPO} (non .git) e {OUT}")


def write_text(rp, content):
    os.makedirs(os.path.dirname(rp), exist_ok=True)
    fd = os.open(rp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(content)


def broker_path(p):
    """Read-only file broker: project, task data, and explicit extra roots
    (repo mode: the repo and the --out folder instead of project and data)."""
    path = os.path.realpath(expand(p))
    roots = [REPO, OUT] if REPO else [os.path.realpath(ROOT), os.path.realpath(GEMINI)]
    roots += [os.path.realpath(os.path.expanduser(x)) for x in
              os.environ.get("AGENT_EXTRA_ROOTS", "").split(os.pathsep) if x]
    if not any(path == root or path.startswith(root + os.sep) for root in roots):
        raise PermissionError("percorso fuori dalle radici autorizzate")
    return path


def cap(s):
    return s if len(s) <= OUT_CAP else s[:OUT_CAP] + f"\n[... troncato, {len(s)} caratteri]"


def tool_list_dir(path):
    p = broker_path(path)
    names = sorted(os.listdir(p))
    return "\n".join(n + ("/" if os.path.isdir(os.path.join(p, n)) else "") for n in names[:1000])


def tool_read_file(path, start=1, end=None):
    p = broker_path(path)
    start = max(1, int(start or 1))
    end = int(end) if end else start + 149
    end = min(end, start + 149)
    out = []
    with open(p, errors="replace") as f:
        for i, line in enumerate(f, 1):
            if i < start:
                continue
            if i > end:
                break
            out.append(f"{i}\t{line.rstrip()}")
    return "\n".join(out) if out else "(nessuna riga in questo intervallo)"


def tool_grep(pattern, path, glob=None, ignore_case=False):
    path = broker_path(path)
    cmd = ["rg", "-n", "--no-heading", "-m", "20", "--max-columns", "200"]
    if ignore_case:
        cmd.append("-i")
    if glob:
        cmd += ["-g", glob]
    cmd += ["-e", pattern, expand(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    lines = r.stdout.splitlines()
    return "\n".join(lines[:60]) + (f"\n[... {len(lines)} risultati, restringi la ricerca]" if len(lines) > 60 else "") \
        or (r.stderr.strip() or "nessun risultato")


def tool_write_file(path, content):
    if REPO:
        try:
            rp = repo_write_path(path)
        except PermissionError as e:
            return f"RIFIUTATO: {e}"
        write_text(rp, content)
        WRITTEN.add(rp)
        return f"scritto {rp} ({len(content)} caratteri)"
    p = expand(path)
    if not (p + "/").startswith(GEMINI + "/"):
        return f"RIFIUTATO: si scrive solo sotto {GEMINI}/"
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(content)
    WRITTEN.add(p)
    return f"scritto {p} ({len(content)} caratteri)"


def tool_edit_file(path, old, new):
    if not REPO:
        return "RIFIUTATO: edit_file esiste solo per i compiti su repo"
    try:
        rp = repo_write_path(path)
    except PermissionError as e:
        return f"RIFIUTATO: {e}"
    if not old:
        return "RIFIUTATO: old vuoto (per un file nuovo usa write_file)"
    if not os.path.isfile(rp):
        return f"file non trovato: {rp}"
    with open(rp, errors="replace") as f:
        text = f.read()
    k = text.count(old)
    if k != 1:
        return (f"testo non trovato in {rp}" if k == 0 else
                f"il testo compare {k} volte in {rp}: aggiungi contesto perché sia unico")
    write_text(rp, text.replace(old, new, 1))
    WRITTEN.add(rp)
    return f"modificato {rp} (-{old.count(chr(10)) + 1} +{new.count(chr(10)) + 1} righe)"


def tool_run_repo(cmd):
    """run in repo mode: repo writable, .git read-only, --out writable, no
    network, empty /tmp, clean environment (no keys from the runner's env)."""
    bw = ["bwrap", "--die-with-parent", "--unshare-net", "--clearenv",
          "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin", "--setenv", "HOME", "/tmp",
          "--setenv", "LANG", os.environ.get("LANG", "C.UTF-8"),
          "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
          "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for system_path in ("/usr", "/bin", "/lib", "/lib64"):
        if os.path.exists(system_path): bw += ["--ro-bind", system_path, system_path]
    # extra roots first: a read-only root that contains the repo must not hide its writable bind
    for x in os.environ.get("AGENT_EXTRA_ROOTS", "").split(os.pathsep):
        x = os.path.realpath(os.path.expanduser(x)) if x else ""
        if x and os.path.isdir(x): bw += ["--ro-bind", x, x]
    bw += ["--bind", REPO, REPO]
    git = os.path.join(REPO, ".git")
    if os.path.lexists(git): bw += ["--ro-bind", git, git]
    bw += ["--bind", OUT, OUT, "--chdir", REPO, "bash", "-c", cmd]
    try:
        r = subprocess.run(bw, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return "timeout (120 s)"
    return f"exit {r.returncode}\n{r.stdout}{r.stderr}"


def tool_run(cmd):
    if REPO:
        return tool_run_repo(cmd)
    # Keep the no-network/read-only sandbox while exposing only the project,
    # task data and explicitly configured work roots to the command broker.
    # Clean environment: the runner's one can hold secrets (PIN, keys).
    bw = ["bwrap", "--die-with-parent", "--unshare-net", "--clearenv",
          "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin", "--setenv", "HOME", "/tmp",
          "--setenv", "LANG", os.environ.get("LANG", "C.UTF-8"),
          "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for system_path in ("/usr", "/bin", "/lib", "/lib64"):
        if os.path.exists(system_path): bw += ["--ro-bind", system_path, system_path]
    roots = [os.path.realpath(ROOT)]
    roots += [os.path.realpath(os.path.expanduser(x)) for x in os.environ.get("AGENT_EXTRA_ROOTS", "").split(os.pathsep) if x]
    for root in dict.fromkeys(roots):
        if os.path.isdir(root): bw += ["--ro-bind", root, root]
    bw += ["--bind", GEMINI, GEMINI, "--chdir", GEMINI, "bash", "-c", cmd]
    try:
        r = subprocess.run(bw, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return "timeout (120 s)"
    return f"exit {r.returncode}\n{r.stdout}{r.stderr}"


# ---- provenance: every hex value and file:line in a report must come from
# what the tools returned during this task
EVIDENCE = []
WRITTEN = set()
HEX = re.compile(r"\b0x[0-9a-fA-F]{2,16}\b")
FILELINE = re.compile(r"([\w./~-]+\.(?:c|h|dtsi|dts|txt|py|yaml|S|config)):(\d+)")


def provenance_problems():
    ev = "\n".join(EVIDENCE)
    ev_ints = {int(h, 16) for h in HEX.findall(ev)}
    # bare hex as sources and dumps print it: tsens@fc4a8000, "17a1: 85", 0000a1b2
    ev_ints |= {int(h, 16) for h in re.findall(r"(?<![\w.])([0-9a-fA-F]{2,16})(?![\w.])", ev)}
    probs = []
    for path in sorted(WRITTEN):
        try:
            text = open(path, errors="replace").read()
        except OSError:
            continue
        for h in sorted(set(HEX.findall(text))):
            if int(h, 16) not in ev_ints:
                probs.append(f"{os.path.basename(path)}: {h} non compare in nessun output letto")
        for f, line in sorted(set(FILELINE.findall(text))):
            name = os.path.basename(f)
            if name not in ev:
                probs.append(f"{os.path.basename(path)}: {f}:{line} — file mai letto/cercato")
            elif not re.search(re.escape(name) + r"[:\t ]" + line + r"\b", ev) and \
                    not re.search(r"(?m)^" + line + r"\t", ev):
                probs.append(f"{os.path.basename(path)}: {f}:{line} — riga mai vista negli output")
    return probs


IMPL = {"list_dir": tool_list_dir, "read_file": tool_read_file, "grep": tool_grep,
        "write_file": tool_write_file, "edit_file": tool_edit_file, "run": tool_run}

REPO_SYSTEM = """Agent. You work on the git repo {repo} (its task branch is already active).
Rules:
- Read with the tools. Never invent values. Not found = "not found".
- Change files only with write_file (whole file) or edit_file (exact replacement), only inside
  {repo} (never .git) and in {out} (the report). Writes anywhere else are refused.
- run: bash in a sandbox, repo writable, .git read-only, no network, empty /tmp, 120 s timeout.
  Use it for syntax checks, tests and real runs.
- Never commit, push or switch branch: the runner checks the work and commits it.
- Follow the work contract in the task message; the report goes in {out}/report.md with its sections.
- End: report written, then a 3-line summary without tools."""

def compact(messages, keep=4, short=200):
    """Keep the last `keep` tool results whole; shorten older ones (small requests
    for low TPM limits). Assistant texts older than that are shortened too.
    Results the model has not seen yet (asked together in its last message) always stay whole."""
    last = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=0)
    tool_idx = [i for i, m in enumerate(messages) if m["role"] == "tool"]
    for i in [i for i in tool_idx[:-keep] if i < last]:
        c = messages[i]["content"]
        if len(c) > short:
            messages[i]["content"] = c[:short] + f" [... {len(c)} caratteri, già letto]"
    for m in messages[2:-2 * keep]:
        if m["role"] == "assistant" and len(m.get("content") or "") > short:
            m["content"] = m["content"][:short] + " [...]"


# Token budget. Two limits, both over a sliding minute and shared by every
# agent process through one ledger file ("time tokens model" lines):
#  - a guard on all agents together, for the gateway: TPM_LIMIT (AGENT_TPM_LIMIT, 0 = off).
#    Keep it far above one request (~12k tokens): at 30000 all agents shared two requests a minute
#  - each model's own limit (tokens and requests per minute), from
#    model-limits.json next to this file, overridden by what the runner
#    learned from rate-limit errors (gemini/logs/model-limits.learned.json).
# With --model auto the runner picks the model itself: the first model of the
# preference list that the gateway reports ready, that supports tool calls and
# that has room right now. So the agents fill each model up to its limit and
# move on to the next one instead of waiting on a rate-limited router.
TPM_LIMIT = int(os.environ.get("AGENT_TPM_LIMIT", "200000"))
TPM_LEDGER = os.path.abspath(os.environ.get("AGENT_TPM_LEDGER", os.path.join(GEMINI, "logs", "tokens.ledger")))
LIMITS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model-limits.json")
LEARNED_FILE = os.path.join(GEMINI, "logs", "model-limits.learned.json")
MODELS_CACHE = os.path.abspath(os.environ.get("AGENT_MODELS_CACHE", os.path.join(GEMINI, "logs", "models.cache.json")))
MODELS_URL = API.replace("/chat/completions", "/models")
TPM_LEARN_TTL = int(os.environ.get("AGENT_TPM_LEARN_TTL", str(6 * 3600)))
# a model with a used-up quota is tried again at most this often, even when the
# gateway says the reset is hours away (keys change, quotas reset early)
PROBE_EVERY = int(os.environ.get("AGENT_COOLDOWN_PROBE", "1800"))
# the gateway itself is down (502/503/504, network error): one short pause
# shared by all runners, instead of resting every model for 15 minutes
GATEWAY_FILE = os.path.join(GEMINI, "logs", "gateway.down")
# models that refused this task's request (400/413/422): skipped by this
# process only, the other tasks keep using them
SKIP = set()


def _locked(path):
    import fcntl
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, "a+")
    fcntl.flock(f, fcntl.LOCK_EX)
    f.seek(0)
    return f


def _json_load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def limits():
    """{"default": {...}, "prefer": [...], "models": {id: {"tpm", "rpm"}}}
    with learned values and cooldowns ("until") merged in."""
    base = _json_load(LIMITS_FILE, {})
    out = {"default": base.get("default", {"tpm": 7000, "rpm": 10}),
           "prefer": base.get("prefer", []), "then": base.get("then", []), "models": dict(base.get("models", {})),
           "avoid_prefix": [str(x) for x in base.get("avoid_prefix", [])]}
    now = time.time()
    for mid, v in _json_load(LEARNED_FILE, {}).items():
        v = dict(v)
        # a learned tokens-per-minute limit expires: without this it only ever
        # went down (to the 4000 floor) and the model stayed throttled for good
        if "tpm" in v and now - float(v.get("tpm_at") or 0) > TPM_LEARN_TTL:
            v.pop("tpm")
        out["models"][mid] = {**out["models"].get(mid, {}), **v}
    # The dashboard's per-model list is the live order for automatic judge
    # and task fallback selection; keep configured entries ahead of defaults.
    configured = _json_load(os.path.join(GEMINI, "settings.json"), {}).get("model_priority", [])
    preferred = list(dict.fromkeys([m for m in configured if m in out["prefer"]] + out["prefer"]))
    if preferred:
        out["prefer"] = preferred
    return out


def model_limit(lim, mid):
    return {**lim["default"], **lim["models"].get(mid, {})}


def learn(mid, **v):
    """Store a learned limit or a cooldown for one model."""
    with _locked(LEARNED_FILE) as f:
        try:
            d = json.loads(f.read() or "{}")
        except ValueError:
            d = {}
        d[mid] = {**d.get(mid, {}), **v}
        f.seek(0)
        f.truncate()
        json.dump(d, f, indent=1)


def gateway_wait():
    """Seconds left of the shared "gateway down" pause (0 = none)."""
    return max(0.0, float(_json_load(GATEWAY_FILE, {}).get("until") or 0) - time.time())


def gateway_fail():
    """The gateway did not answer: pause all runners 15 s, doubling up to 120 s
    while it keeps failing. Requests already in flight when the pause started
    do not lengthen it."""
    with _locked(GATEWAY_FILE) as f:
        try:
            d = json.loads(f.read() or "{}")
        except ValueError:
            d = {}
        now = time.time()
        if float(d.get("until") or 0) > now:
            return
        n = int(d.get("n") or 0) + 1
        f.seek(0)
        f.truncate()
        json.dump({"until": now + min(120, 15 * 2 ** (n - 1)), "n": n, "since": d.get("since") or now}, f)


def gateway_ok():
    try:
        os.remove(GATEWAY_FILE)
    except OSError:
        pass


def ready_models(key):
    """Model ids the gateway can run now with tool calls (cached 2 minutes)."""
    c = _json_load(MODELS_CACHE, {})
    if time.time() - c.get("t", 0) < 120:
        return set(c.get("ids", []))
    try:
        r = requests.get(MODELS_URL, headers={"Authorization": f"Bearer {key}"}, timeout=30)
        ids = [m["id"] for m in r.json()["data"]
               if m.get("execution_status") == "ready" and m.get("available")
               and "tools" in (m.get("supported_parameters") or [])]
    except Exception:
        return set(c.get("ids", []))
    with open(MODELS_CACHE, "w") as f:
        json.dump({"t": time.time(), "ids": ids}, f)
    return set(ids)


def _rows(f, now):
    rows = []
    for line in f:
        try:
            t, n, *m = line.split()	# old runners wrote "time tokens"
            t, n, mid = float(t), int(n), (m or ["auto"])[0]
        except ValueError:
            continue
        # a booking stays for a minute, one bigger than the cap proportionally
        # longer (12k tokens with a 7k cap: ~103 s)
        span = 60 * max(1.0, n / TPM_LIMIT) if TPM_LIMIT else 60
        if now - t < span:
            rows.append((t, n, mid))
    return rows


def _write(f, rows):
    f.seek(0)
    f.truncate()
    f.writelines(f"{t:.1f} {n} {mid}\n" for t, n, mid in rows)


def _settle(booked, used, mid):
    """Put the tokens really used in place of the booked ones: same request, so it is not counted twice."""
    with _locked(TPM_LEDGER) as f:
        rows = _rows(f, time.time())
        for i in range(len(rows) - 1, -1, -1):
            if rows[i][1:] == (booked, mid):
                rows[i] = (rows[i][0], used, mid)
                break
        _write(f, rows)


def _reserve(estimate, candidates, lim):
    """Atomically pick the first candidate with room (global cap, model's
    tokens and requests per minute, no cooldown) and book the request on it.
    Returns (model, 0, "") or (None, seconds to wait, why): why is "gateway"
    (the gateway is down), "cap" (the owner's cap on all agents), "cooldown"
    (every candidate is resting after an error) or "busy" (at least one
    candidate is only at its per-minute limit: it is free again within a minute)."""
    gw = gateway_wait()
    if gw > 0:
        return None, max(1.0, gw), "gateway"
    with _locked(TPM_LEDGER) as f:
        now = time.time()
        rows = _rows(f, now)
        recent = [r for r in rows if now - r[0] < 60]
        used = sum(n for _, n, _ in rows)
        if TPM_LIMIT and rows and used + estimate > TPM_LIMIT:
            _write(f, rows)
            return None, max(1.0, min(60 * max(1.0, n / TPM_LIMIT) - (now - t)
                                      for t, n, _ in rows)), "cap"
        waits = []
        cooling = 0
        for mid in candidates:
            ml = model_limit(lim, mid)
            if ml.get("until", 0) > now:
                waits.append(ml["until"] - now)
                cooling += 1
                continue
            mine = [(t, n) for t, n, m in recent if m == mid]
            tok = sum(n for _, n in mine)
            if len(mine) >= ml["rpm"] or (mine and tok + estimate > ml["tpm"]):
                waits.append(60 - (now - min(t for t, _ in mine)))
                continue
            rows.append((now, estimate, mid))
            _write(f, rows)
            return mid, 0, ""
        _write(f, rows)
        why = "cooldown" if candidates and cooling == len(candidates) else "busy"
        return None, max(1.0, min(waits or [10.0])), why


TEAM = [m.strip() for m in os.environ.get("AGENT_TEAM", "").split(",") if m.strip()]


class ApiCooldownFallback(RuntimeError):
    """The API pool stayed unavailable long enough to hand the task to a CLI."""


# cooldown waits seen by this process (the whole task, not one call): when
# there are too many, the task is handed to a subscription CLI (settings.json
# "api_fallback": {enabled, cooldowns, order})
CD_WAITS = {"n": 0}

# "cooldowns": waits in a row with the whole pool resting (or the gateway down)
# before the handoff; "max_wait_s": when the first model comes back later than
# this, the handoff is immediate (no point in counting waits)
API_FALLBACK_DEFAULT = {"enabled": True, "cooldowns": 8, "max_wait_s": 120,
                        "order": ["cli:vibe", "cli:codex", "cli:claude"]}


def api_fallback_cfg():
    cfg = dict(API_FALLBACK_DEFAULT)
    v = _json_load(os.path.join(GEMINI, "settings.json"), {}).get("api_fallback")
    if isinstance(v, dict):
        cfg["enabled"] = bool(v.get("enabled", cfg["enabled"]))
        try:
            cfg["cooldowns"] = max(1, min(120, int(v.get("cooldowns") or 8)))
        except (TypeError, ValueError):
            pass
        try:
            cfg["max_wait_s"] = max(30, min(3600, int(v.get("max_wait_s") or 120)))
        except (TypeError, ValueError):
            pass
        order = [str(x) for x in (v.get("order") or [])
                 if isinstance(x, str) and x.startswith("cli:")]
        if order:
            cfg["order"] = list(dict.fromkeys(order))[:6]
    return cfg


def cli_limited():
    """cli:<name> executors at their usage limit right now (same rules as
    queue.sh: cli-limits.json written by cli-run.sh, plan quota at 100%)."""
    now = time.time()
    out = {k for k, v in _json_load(os.path.join(GEMINI, "cli-limits.json"), {}).items()
           if isinstance(v, (int, float)) and v > now}
    for k, q in _json_load(os.path.join(GEMINI, "cli-quota.json"), {}).items():
        if isinstance(q, dict) and now - float(q.get("at", 0) or 0) < 1800 and \
                any(isinstance(w, dict) and w.get("pct", 0) >= 100
                    for w in q.get("windows", [])):
            out.add("cli:" + str(k))
    return out


def hosts_down(ttl=900):
    """SSH clients a task was paused on in the last ttl seconds: cli-run.sh
    leaves logs/<task>.remote-paused when the client refuses or does not
    answer, and the queue's retries keep the file fresh while it is down."""
    tm = _json_load(os.path.join(GEMINI, "task-models.json"), {})
    now, out = time.time(), set()
    for p in glob.glob(os.path.join(GEMINI, "logs", "*.remote-paused")):
        try:
            if now - os.path.getmtime(p) > ttl:
                continue
        except OSError:
            continue
        m = re.match(r"\d+", os.path.basename(p))
        ex = str(tm.get(m.group(0).lstrip("0") or "0", "")) if m else ""
        if "@" in ex:
            out.add(ex.split("@", 1)[1])
    return out


def handoff_to_cli(num, name, model, log):
    """Too many cooldown waits on this task: assign it to the first free CLI
    of the configured order (task-models.json, like the dashboard does) and
    let the queue/watchdog relaunch it there. Plain "cli:<name>" entries run
    locally when the binary exists, else on the first configured SSH host
    (the subscription clients live on the client machines). Returns the
    executor or None."""
    cfg = api_fallback_cfg()
    limited = cli_limited()
    st = _json_load(os.path.join(GEMINI, "settings.json"), {})
    hosts = [str(h) for h in st.get("remote_hosts") or []]
    # a client that just refused or did not answer (a task paused on it in
    # the last 15 minutes) is not a place to send work: the task would only
    # sit there paused. With no CLI left the task stays on the API.
    down = hosts_down()
    picked = None
    for entry in cfg["order"]:
        if entry in limited or any(k.startswith(entry + "@") for k in limited):
            continue
        target = entry
        if "@" in entry:
            if entry.split("@", 1)[1] in down:
                continue
        elif hosts and not shutil.which(entry[4:]):
            up = [h for h in hosts if h not in down]
            if not up:
                continue
            target = entry + "@" + up[0]
        if target in limited:
            continue
        picked = target
        break
    if not picked:
        if down and log and not CD_WAITS.get("no_host"):
            CD_WAITS["no_host"] = True
            log.write(json.dumps({"step": "fallback", "t": round(time.time(), 1), "from": model,
                                  "to": None, "cooldowns": CD_WAITS["n"],
                                  "note": "client non raggiungibili (%s): resto su API" % ", ".join(sorted(down))}) + "\n")
            log.flush()
            print(f"[{name}] fallback non possibile: client non raggiungibili ({', '.join(sorted(down))}), resto su API",
                  file=sys.stderr, flush=True)
        return None
    # a subscription CLI only runs repo tasks (cli-run.sh needs a workdir):
    # without one, give the task the default workdir (settings
    # cli_fallback_workdir or AGENT_WORKDIR) so the CLI can actually take it
    wd_path = os.path.join(GEMINI, "task-workdirs.json")
    assigned_wd = None
    if not _json_load(wd_path, {}).get(str(num)):
        cand = str(st.get("cli_fallback_workdir") or os.environ.get("AGENT_WORKDIR") or "").strip()
        if cand and os.path.isdir(cand):
            with _locked(wd_path) as f:
                try:
                    wdm = json.loads(f.read() or "{}")
                except ValueError:
                    wdm = {}
                wdm[str(num)] = cand
                f.seek(0)
                f.truncate()
                json.dump(wdm, f, indent=1)
            assigned_wd = cand
        else:
            if log and not CD_WAITS.get("no_wd"):
                CD_WAITS["no_wd"] = True
                log.write(json.dumps({"step": "fallback", "t": round(time.time(), 1), "from": model,
                                      "to": None, "cooldowns": CD_WAITS["n"],
                                      "note": "task senza workdir e nessuna workdir di default configurata: resto su API"}) + "\n")
                log.flush()
            print(f"[{name}] fallback non possibile: la task non ha una workdir e non c'è una di default, resto su API", file=sys.stderr, flush=True)
            return None
    path = os.path.join(GEMINI, "task-models.json")
    with _locked(path) as f:
        try:
            tm = json.loads(f.read() or "{}")
        except ValueError:
            tm = {}
        tm[str(num)] = picked
        f.seek(0)
        f.truncate()
        json.dump(tm, f, indent=1)
    if log:
        ev = {"step": "fallback", "t": round(time.time(), 1), "from": model,
              "to": picked, "cooldowns": CD_WAITS["n"]}
        if assigned_wd:
            ev["workdir"] = assigned_wd
        log.write(json.dumps(ev) + "\n")
        log.flush()
    print(f"[{name}] fallback API->CLI dopo {CD_WAITS['n']} attese di cooldown: "
          f"compito assegnato a {picked} (rc=3, la coda lo rilancia lì)", file=sys.stderr, flush=True)
    return picked


def candidates(lim, ready):
    """Models to try for "auto", best first: the preferred ones, then "then", then any other ready one.
    The router ("auto") only when the list is not known: it may pick a model too small for the work."""
    order = {m: i for i, m in enumerate(lim["prefer"] + [m for m in lim.get("then", []) if m not in lim["prefer"]])}
    avoid = tuple(lim.get("avoid_prefix", []))
    return sorted((m for m in ready if m in order or not m.startswith(avoid)),
                  key=lambda m: (order.get(m, len(order)), m)) or ["auto"]


def call(key, model, messages, tools, log=None, cooldown_limit=0, max_wait=0):
    # model: "auto", one model id, or a list of ids to rotate on (reviewers)
    pool = [m for m in model] if isinstance(model, (list, tuple)) else None
    if pool:
        model = "+".join(pool)
    body = {"model": model, "messages": messages, "tools": tools}
    estimate = len(json.dumps(body)) // 3 + 1500	# prompt + room for the answer
    # errors: failures that say nothing about one model (unknown HTTP codes,
    # a fixed model refusing the request); soft: one model resting or skipped,
    # the next one is tried at once, so they must not end the task early
    errors = soft = 0
    while errors < 12 and soft < 80:
        lim = limits()
        if pool:
            cands = list(pool)
        elif model == "auto" and TEAM:
            ready = ready_models(key)
            cands = [m for m in TEAM if m in ready] or list(TEAM)
        elif model == "auto":
            cands = candidates(lim, ready_models(key))
        else:
            ml = model_limit(lim, model)
            if ml.get("until", 0) - time.time() > 300:
                # fixed model in a long cooldown (task 228): fall back to the
                # automatic rotation instead of waiting for the reset
                cands = candidates(lim, ready_models(key))
            else:
                cands = [model]
        cands = [m for m in cands if m not in SKIP] or cands
        mid, wait, why = _reserve(estimate, cands, lim)
        if not mid:
            # only a pool that is really unavailable (every model resting, or
            # the gateway down) counts towards the handoff to a CLI: a model
            # at its per-minute limit or the owner's cap frees up by itself
            real = why in ("cooldown", "gateway")
            if real:
                CD_WAITS["n"] += 1
                CD_WAITS.setdefault("since", time.time())
            # log the wait so the task is not "stale" (watchdog) while every
            # model is in cooldown: retry in <=60 s and say so
            if log:
                log.write(json.dumps({"step": "cd", "t": round(time.time(), 1), "model": model,
                                      "wait": round(min(wait, 60)), "why": why,
                                      "free_in": round(wait)}) + "\n")
                log.flush()
            # hand off after too many waits in a row, or at once when the
            # first model comes back too late, or when the pool has been
            # unavailable for max_wait seconds already
            if cooldown_limit and real and (
                    CD_WAITS["n"] >= cooldown_limit
                    or (max_wait and (wait > max_wait or time.time() - CD_WAITS["since"] >= max_wait))):
                raise ApiCooldownFallback(CD_WAITS["n"])
            label = {"gateway": "gateway non raggiungibile", "cap": "tetto token di tutti gli agenti",
                     "cooldown": "modelli in cooldown", "busy": "modelli occupati"}[why]
            print(f"[{time.strftime('%H:%M:%S')}] api wait: {label}, riprovo tra {min(wait, 60):.0f}s", file=sys.stderr, flush=True)
            time.sleep(min(wait, 60))
            continue
        body["model"] = mid
        r = None
        try:
            streaming = log is not None
            r = requests.post(API, headers={"Authorization": f"Bearer {key}"},
                              json={**body, "stream": streaming}, timeout=300, stream=streaming)
            if r.status_code == 200 and streaming:
                # SSE stream: write the partial answer to the log as it arrives,
                # so the dashboard shows it live ("scrive…")
                content, usage, chunk_model = "", {}, None
                # OpenAI-compatible servers stream a function call in several
                # deltas.  Keep the fragments by their `index`: otherwise a
                # real write_file call is returned as an empty text reply and
                # the runner keeps sending futile nudges (and may eventually
                # create its own draft report).
                stream_calls = {}
                lastw = 0.0
                for line in r.iter_lines(decode_unicode=True):
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    chunk_model = chunk.get("model") or chunk_model
                    delta = ((chunk.get("choices") or [{}])[0].get("delta") or {})
                    part = delta.get("content")
                    if part:
                        content += part
                        now = time.time()
                        if now - lastw > 0.5:
                            lastw = now
                            log.write(json.dumps({"step": "s", "t": round(now, 1),
                                                  "model": chunk_model or mid, "stream": content}) + "\n")
                            log.flush()
                    for tc in delta.get("tool_calls") or []:
                        i = tc.get("index", 0)
                        old = stream_calls.setdefault(i, {"id": "", "type": "function",
                                                         "function": {"name": "", "arguments": ""}})
                        if tc.get("id"):
                            old["id"] = tc["id"]
                        if tc.get("type"):
                            old["type"] = tc["type"]
                        fun = tc.get("function") or {}
                        if fun.get("name"):
                            old["function"]["name"] += fun["name"]
                        if fun.get("arguments"):
                            old["function"]["arguments"] += fun["arguments"]
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                message = {"role": "assistant", "content": content}
                if stream_calls:
                    message["tool_calls"] = [stream_calls[i] for i in sorted(stream_calls)]
                out = {"choices": [{"message": message}],
                       "usage": usage, "model": chunk_model or mid, "_picked": mid}
                used = int((usage or {}).get("total_tokens") or estimate)
                _settle(estimate, used, mid)
                gateway_ok()
                CD_WAITS["n"] = 0
                CD_WAITS.pop("since", None)
                return out
            if r.status_code == 200:
                out = r.json()
                used = int((out.get("usage") or {}).get("total_tokens") or estimate)
                _settle(estimate, used, mid)
                out["_picked"] = mid
                gateway_ok()
                CD_WAITS["n"] = 0
                CD_WAITS.pop("since", None)
                return out
            if r.status_code == 429:
                # compact: only the error code and when the limit resets matter
                code_txt = (re.search(r'"code"\s*:\s*"([^"]+)"', r.text) or [None, "rate_limit"])[1]
                m = re.search(r"Soonest reset\s*~?\s*([0-9.]+)\s*([smhd])", r.text)
                reset = (" ~" + m.group(1) + m.group(2)) if m else ""
                if not reset:
                    mm = re.search(r'"retryAtMs"\s*:\s*(\d+)', r.text)
                    if mm:
                        reset = " ~%d min" % max(1, round((int(mm.group(1)) / 1000 - time.time()) / 60))
                err = f"HTTP 429 {code_txt}{reset}"
            else:
                err = f"HTTP {r.status_code}: {r.text[:120]}"
            code = r.status_code
        except requests.RequestException as e:
            err, code = str(e), 0
        print(f"api error on {mid} ({err})", file=sys.stderr, flush=True)
        now = time.time()
        if code in (0, 502, 503, 504):
            # the gateway (or the proxy in front of it), not this model: one
            # short pause for every runner. The model rests a minute too, in
            # case the fault is its provider: the next try goes to another one
            # and a success there clears the pause.
            soft += 1
            gateway_fail()
            if mid != "auto":
                learn(mid, until=now + 60)
            continue
        if code in (400, 413, 422) and mid != "auto" and len(cands) > 1:
            # this request does not fit this model (too long, unsupported
            # parameter): skip it for this task only, the others still use it
            soft += 1
            SKIP.add(mid)
            continue
        if code in (404, 429):
            # this model: rest it and try the next one now. A 429 also teaches
            # its limit: what we sent it in the last minute was too much.
            soft += 1
            rest = 90 if code == 429 else 900
            ra = r.headers.get("retry-after", "")
            if ra.isdigit():
                rest = max(rest, int(ra))
            # the gateway (FreeLLMAPI-style) says when the model is free again ("retryAtMs")
            m = re.search(r'"retryAtMs"\s*:\s*(\d+)', r.text)
            if m:
                rest = max(30, int(m.group(1)) / 1000 - now)
            v = {"until": now + min(rest, PROBE_EVERY)}
            if rest > PROBE_EVERY:
                v["reset"] = now + rest	# what the gateway said; "until" is the next probe
            # a short wait means too many tokens in the minute: learn the
            # limit. A long one is a used-up quota, not a per-minute limit.
            if code == 429 and rest <= 120 and mid != "auto":
                with _locked(TPM_LEDGER) as f:
                    rows = _rows(f, now)
                sent = sum(n for t, n, m in rows if m == mid and now - t < 60)
                if sent and sent <= model_limit(lim, mid)["tpm"]:
                    base = _json_load(LIMITS_FILE, {})
                    conf = {**base.get("default", {}), **base.get("models", {}).get(mid, {})}.get("tpm", 7000)
                    v["tpm"] = max(4000, int(conf * 0.1), int(sent * 0.8))
                    v["tpm_at"] = now
            learn(mid, **v)
            continue
        errors += 1
        time.sleep(min(120, 10 * 2 ** min(errors, 4)))
    raise SystemExit("api: troppi errori")


REVIEW_DIR = os.path.join(GEMINI, "review")
REVIEW_SYSTEM = """Revisore. Un altro modello ha fatto il compito sotto e ha scritto il report.
Controlla OGNI dato del report (file:riga, valori, nomi) rileggendo i sorgenti con gli strumenti.
Non fidarti del report. Dati non trovati nei sorgenti = errore.
Scrivi con write_file il file di revisione indicato: prima riga esattamente
"VERDETTO: OK" (tutto giusto), "VERDETTO: CORRETTO" (c'erano errori e hai riscritto il report
con write_file sullo stesso percorso) oppure "VERDETTO: SCARTATO" (troppi dati inventati).
Poi l'elenco degli errori trovati, ognuno con file:riga della prova. Frasi corte."""


def main_model(counts):
    """The model that did most of the steps (not the router)."""
    real = {m: n for m, n in counts.items() if m and m != "auto"}
    return max(real, key=real.get) if real else None


def pick_reviewers(worker, key):
    """The models ranked above the worker in the prefer list that are ready
    now, best first; empty = nobody above it (the worker was the best): Claude.
    All of them, not only the first: one reviewer at its per-minute limit made
    every review wait a minute per step while the others were free."""
    lim = limits()
    prefer = lim["prefer"]
    top = prefer.index(worker) if worker in prefer else len(prefer)
    ready = ready_models(key)
    now = time.time()
    return [m for m in prefer[:top]
            if m in ready and model_limit(lim, m).get("until", 0) <= now]


def hand_to_claude(name, task_text, wanted, worker, why):
    os.makedirs(REVIEW_DIR, exist_ok=True)
    with open(os.path.join(REVIEW_DIR, name + ".claude.md"), "w") as f:
        f.write(f"# Revisione per Claude: {name}\n\nModello: {worker}. Motivo: {why}.\n"
                "Report: " + ", ".join(wanted) + "\n\n## Compito\n\n" + task_text)
    print(f"[{name}] revisione passata a Claude ({why})", flush=True)


def review(key, name, task_text, wanted, worker, log, max_steps=14):
    """Second pass by a better-ranked model; the best model's work goes to
    Claude (a file in gemini/review/ that the hourly checks read)."""
    reports = [w for w in wanted if os.path.exists(w)]
    if not reports:
        return
    reviewers = pick_reviewers(worker, key)
    reviewer = ", ".join(reviewers)
    if not reviewers:
        hand_to_claude(name, task_text, wanted, worker,
                       "primo della lista" if worker else "modello sconosciuto")
        return
    os.makedirs(REVIEW_DIR, exist_ok=True)
    out = os.path.join(REVIEW_DIR, name + ".md")
    body = "".join(f"\n\n## Report `{r}`\n\n" + open(r, errors="replace").read()[:8000]
                   for r in reports)
    messages = [{"role": "system", "content": REVIEW_SYSTEM + "\n" + SYSTEM},
                {"role": "user", "content": f"File di revisione da scrivere: `{out}`.\n\n"
                 f"## Compito (fatto da {worker})\n\n{task_text}{body}"}]
    print(f"[{name}] revisione: {worker} -> {reviewer}", flush=True)
    for step in range(max_steps):
        compact(messages)
        try:
            d = call(key, reviewers, messages, TOOLS, log=log)
        except SystemExit:
            hand_to_claude(name, task_text, wanted, worker, f"revisore {reviewer} non disponibile")
            return
        msg = d["choices"][0]["message"]
        log.write(json.dumps({"step": f"r{step}", "t": round(time.time(), 1), "model": d.get("model"),
                              "picked": d.get("_picked"), "usage": d.get("usage"),
                              "review": True, "msg": msg}) + "\n")
        log.flush()
        calls = msg.get("tool_calls") or []
        messages.append({"role": "assistant", "content": msg.get("content") or "",
                         **({"tool_calls": calls} if calls else {})})
        if not calls:
            if not os.path.exists(out) and step < max_steps - 1:
                messages.append({"role": "user", "content": f"Scrivi ora `{out}` con write_file."})
                continue
            break
        for c in calls:
            fn = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
                res = IMPL[fn](**args) if fn in IMPL else f"strumento sconosciuto {fn}"
            except Exception as e:
                res = f"errore: {type(e).__name__}: {e}"
            res = cap(str(res))
            log.write(json.dumps({"step": f"r{step}", "t": round(time.time(), 1), "tool": fn,
                                  "args": c["function"].get("arguments"), "result": res[:2000],
                                  "review": True}) + "\n")
            messages.append({"role": "tool", "tool_call_id": c.get("id", fn), "content": res})
    verdict = "nessun verdetto"
    if os.path.exists(out):
        verdict = (open(out, errors="replace").readline().strip() or verdict)
    else:
        hand_to_claude(name, task_text, wanted, worker, f"{reviewer} non ha scritto la revisione")
    print(f"[{name}] revisione {reviewer}: {verdict}", flush=True)


def api_key():
    k = os.environ.get("AGENT_API_KEY")
    if k:
        return k.strip()
    p = os.environ.get("AGENT_API_KEY_FILE") or os.environ.get("AGENT_API_KEY_PATH")
    if p and os.path.isfile(p):
        return open(p).read().strip()
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from keyring import keyring as kr	# the bundled keyring/ package
        k = kr.get_key("llm")
        if k:
            return k.strip()
    except Exception:
        pass
    p = os.path.abspath(os.path.expanduser(os.environ.get("AGENT_API_KEY_PATH", os.path.join(HOME, ".config/agent-keys/llm.key"))))
    if os.path.exists(p):
        return open(p).read().strip()
    raise SystemExit("no API key: set AGENT_API_KEY, AGENT_API_KEY_FILE, keyring 'llm' or AGENT_API_KEY_PATH")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("task")
    ap.add_argument("--model", default="auto")
    ap.add_argument("--max-steps", type=int, default=None,
                    help="step limit (default 25; 60 with --repo)")
    ap.add_argument("--no-review", action="store_true",
                    help="skip the second pass by a better-ranked model")
    ap.add_argument("--repo", help="work on this git repo (see repo mode above)")
    ap.add_argument("--out", help="repo mode: folder for report.md (default AGENT_DATA/cli-out/<task>)")
    ap.add_argument("--brief", help="repo mode: prompt file to use instead of the task file")
    a = ap.parse_args()
    global REPO, OUT

    task_path = expand(a.task)
    name = os.path.splitext(os.path.basename(task_path))[0]
    m = re.match(r"(\d+)", name)
    num = m.group(1) if m else name
    text = open(task_path).read()
    if a.repo:
        REPO = os.path.realpath(os.path.expanduser(a.repo))
        if not os.path.isdir(REPO):
            raise SystemExit(f"--repo: {REPO} non è una cartella")
        OUT = os.path.realpath(os.path.expanduser(a.out or os.path.join(GEMINI, "cli-out", name)))
        if inside(OUT, REPO) or inside(REPO, OUT):
            raise SystemExit("--out deve essere separato dal repo")
        os.makedirs(OUT, exist_ok=True)
        if a.brief:
            text = open(os.path.expanduser(a.brief)).read()
        rules = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cli-rules.md")
        if "CONTRATTO DI LAVORO" not in text and os.path.exists(rules):
            text += "\n\n---\n" + open(rules).read() + \
                f"\n## Limiti di questo compito\n- Repo: {REPO}.\n- Report: scrivilo in {OUT}/report.md.\n"
    max_steps = a.max_steps or (60 if REPO else 25)

    key = api_key()
    if REPO:
        os.makedirs(OUT, exist_ok=True)
        log = open(os.path.join(OUT, "agent.jsonl"), "a")
    else:
        os.makedirs(os.path.join(GEMINI, "logs"), exist_ok=True)
        log = open(os.path.join(GEMINI, "logs", name + ".jsonl"), "a")

    if REPO:
        desc = {"write_file": "Write (overwrite) a file inside the repo (not .git) or the report folder.",
                "run": "Run a shell command (bash) in a sandbox without network: repo writable, "
                       ".git read-only, empty /tmp. 120 s timeout."}
        tools = [{"type": "function", "function": {**t["function"], "description": desc[t["function"]["name"]]}}
                 if t["function"]["name"] in desc else t for t in TOOLS] + [EDIT_TOOL]
        impl = dict(IMPL)
        system = REPO_SYSTEM.format(repo=REPO, out=OUT)
        wanted = [os.path.join(OUT, "report.md")]
    else:
        tools, impl, system = TOOLS, {k: v for k, v in IMPL.items() if k != "edit_file"}, SYSTEM
        # reports the task asks for: backquoted paths inside the data folder
        wanted = [expand(p) for p in re.findall(r"`([^`\s]+)`", text)
                  if not p.endswith("/") and (expand(p) + "/").startswith(GEMINI + "/")]
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": text}]
    t0 = time.time()
    steps_by = {}
    nudges = 0
    af = api_fallback_cfg()
    af_on = af["enabled"] and not REPO   # repo mode is driven by cli-run.sh
    for step in range(max_steps):
        compact(messages)
        if step == max_steps - 5 and any(not os.path.exists(w) for w in wanted):
            # owner's rule: never end a task empty-handed
            messages.append({"role": "user", "content":
                "Restano 5 passi. Scrivi ADESSO il report con write_file usando solo "
                "quello che hai già trovato; quello che manca scrivilo come "
                "\"da verificare\". Non fare altre ricerche."})
        while True:
            try:
                d = call(key, a.model, messages, tools, log=log,
                         cooldown_limit=af["cooldowns"] if af_on else 0,
                         max_wait=af["max_wait_s"] if af_on else 0)
                break
            except ApiCooldownFallback:
                # too many cooldown waits: hand the task to a free CLI; the
                # queue/watchdog relaunches it with the new executor
                picked = handoff_to_cli(num, name, a.model, log) if af_on else None
                if picked:
                    return 3
                time.sleep(30)   # every CLI is limited too: keep waiting on the API
        steps_by[d.get("_picked") or d.get("model")] = steps_by.get(d.get("_picked") or d.get("model"), 0) + 1
        msg = d["choices"][0]["message"]
        log.write(json.dumps({"step": step, "t": round(time.time(), 1), "model": d.get("model"),
                              "picked": d.get("_picked"), "usage": d.get("usage"), "msg": msg}) + "\n")
        log.flush()
        calls = msg.get("tool_calls") or []
        messages.append({"role": "assistant", "content": msg.get("content") or "",
                         **({"tool_calls": calls} if calls else {})})
        if not calls and nudges < 4:
            content = msg.get("content") or ""
            missing = [p for p in wanted if not (os.path.exists(p) and os.path.getmtime(p) >= t0)]
            fake = re.search(r"<invoke|function_call|<tool_call|\"name\"\s*:\s*\"(grep|read_file|run|write_file|edit_file)", content)
            if fake or missing:
                nudges += 1
                why = ("Hai scritto una chiamata a strumento come testo: usa il tool calling vero."
                       if fake else
                       "Il compito non è finito: manca " + ", ".join(missing) + ". Scrivilo con write_file.")
                messages.append({"role": "user", "content": why + " Poi continua il compito."})
                log.write(json.dumps({"step": step, "t": round(time.time(), 1), "nudge": why}) + "\n")
                continue
        if not calls and not REPO:	# repo mode: cli-run.sh checks the work
            probs = provenance_problems()
            if probs and nudges < 6:
                nudges += 1
                why = ("Verifica automatica: nel report ci sono dati che non vengono dagli strumenti. "
                       "Per ciascuno: rileggilo con uno strumento e correggilo, oppure sostituiscilo con "
                       "'non verificato'. Problemi:\n- " + "\n- ".join(probs[:20]))
                messages.append({"role": "user", "content": why})
                log.write(json.dumps({"step": step, "t": round(time.time(), 1), "nudge": why}) + "\n")
                continue
            if probs:
                for path in sorted(WRITTEN):
                    if path.endswith(".md"):
                        with open(path, "a") as f:
                            f.write("\n\n## Verifica automatica: dati NON trovati negli output degli strumenti\n"
                                    + "\n".join("- " + p for p in probs) + "\n")
        if not calls:
            missing = [w for w in wanted if not os.path.exists(w)]
            if missing and nudges < 8:
                # the model stopped without writing the report: do NOT end the
                # task, force a write_file call (with an example to copy) and go on
                nudges += 1
                why = ("Il compito NON è finito: manca " + ", ".join(missing) +
                       ". DEVI chiamare lo strumento write_file ORA, con path esatto e content completo. "
                       "Esempio di chiamata da fare subito: "
                       '{"name":"write_file","arguments":{"path":"' + missing[0] + '","content":"# Report\\n\\n..."}}'
                       + " Senza quel file il compito riparte.")
                messages.append({"role": "user", "content": why})
                log.write(json.dumps({"step": step, "t": round(time.time(), 1), "nudge": why}) + "\n")
                log.flush()
                continue
            if missing and nudges >= 8:
                # fallback: the runner writes a draft report from the evidence,
                # so the task can close (FATTO) and be reviewed instead of looping
                stub = ("# Report (bozza automatica del runner)\n\nIl modello non ha scritto il report dopo 8 richiami. "
                        "Evidenze raccolte:\n\n" + "\n".join("- " + str(e)[:300] for e in EVIDENCE[-20:]) +
                        "\n\nDa completare alla prossima revisione.\n")
                try:
                    with open(missing[0], "w") as f:
                        f.write(stub)
                    print(f"[{name}] report bozza scritto dal runner: {missing[0]}", file=sys.stderr)
                    missing = [w for w in wanted if not os.path.exists(w)]
                except OSError as e:
                    print(f"[{name}] impossibile scrivere la bozza: {e}", file=sys.stderr)
            print(f"[{name}] fine dopo {step + 1} passi ({d.get('model')}):\n{msg.get('content')}")
            if REPO:	# FATTO, commit and review: cli-run.sh, after its checks
                return 0
            if missing:
                # no report, no FATTO: the task stays pending and the queue
                # (watchdog) runs it again — a task is done only with its report
                print(f"[{name}] report mancante ({', '.join(missing)}): FATTO non scritto, la coda la rilancia", file=sys.stderr)
                log.write(json.dumps({"step": step, "t": round(time.time(), 1),
                                      "nudge": "Report mancante: scrivi il file .md indicato nel compito prima di terminare."}) + "\n")
                log.flush()
                return 2
            with open(os.path.join(GEMINI, "STATO.md"), "a") as f:
                f.write(f"\nFATTO {num}\n")
            if not a.no_review:
                review(key, name, text, wanted, main_model(steps_by), log)
            return 0
        for c in calls:
            fn = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
                res = impl[fn](**args) if fn in impl else f"strumento sconosciuto {fn}"
            except Exception as e:  # report tool errors to the model
                res = f"errore: {type(e).__name__}: {e}"
            EVIDENCE.append(str(res)[:60000])
            res = cap(str(res))
            log.write(json.dumps({"step": step, "t": round(time.time(), 1), "tool": fn, "args": c["function"].get("arguments"),
                                  "result": res[:2000]}) + "\n")
            messages.append({"role": "tool", "tool_call_id": c.get("id", fn), "content": res})
    print(f"[{name}] interrotto: {max_steps} passi senza fine", file=sys.stderr)
    if REPO:
        return 2
    if wanted and all(os.path.exists(w) for w in wanted):
        # the report is there: count the task as done, so the queue does not
        # run it again
        print(f"[{name}] report presente: segnato come fatto", file=sys.stderr)
        with open(os.path.join(GEMINI, "STATO.md"), "a") as f:
            f.write(f"\nFATTO {num}\n")
        if not a.no_review:
            review(key, name, text, wanted, main_model(steps_by), log)
    return 2


if __name__ == "__main__":
    sys.exit(main())
