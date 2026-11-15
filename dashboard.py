#!/usr/bin/env python3
"""
Live page of the agents run by agent.py / queue.sh.

  python3 dashboard.py [port]          (default 8765)

One page laid out like a chat app: the tasks on the left, the selected
task's "conversation" (model turns told in plain words, tool calls, nudges,
review) in the middle with a box to send a correction, its description,
reports and review on the right. On a phone: the task list on its own
screen, a task opens full screen with a back button, details as tabs below.
Also: analytics (models ranked by quality, tokens, steps, with charts), task
priority and per-task executor (API model or a subscription CLI: claude,
codex, gemini), settings (title, theme, refresh, judge model, CLIs, project
folder, API key) and the project's git state. Everything is read from the
data folder on each request.
Environment:
  AGENT_DATA       data folder (tasks/, logs/, review/, STATO.md); default ./agents
  AGENT_WORKDIR    the project (git info); default: the data folder's parent
  AGENT_DASH_HOST  address to listen on (default 127.0.0.1; 0.0.0.0 = LAN)
  AGENT_DASH_PIN   PIN asked for changes coming from another device; if empty,
                   no PIN is asked (the owner removed it)
Files the page writes in the data folder: settings.json (shared with
agent.py: judge, CLIs), priority.json, task-models.json. The API key goes to
keyring/ (~/.config/agent-keys/keys.json, mode 600), never into the project.
A correction or a new task starts queue.sh (next to this file) if no queue runs.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import threading
import uuid
import select
import signal
import mimetypes
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    from keyring import keyring as kr
except Exception:	# keyring/ missing: no key field
    kr = None

G = os.path.abspath(os.environ.get("AGENT_DATA", os.path.join(os.getcwd(), "agents")))
ROOT = os.path.dirname(G)
HOST = os.environ.get("AGENT_DASH_HOST", "127.0.0.1")
PIN = os.environ.get("AGENT_DASH_PIN", "")
TASKS = os.path.join(G, "tasks")
LOGS = os.path.join(G, "logs")
REVIEW = os.path.join(G, "review")
STATO = os.path.join(G, "STATO.md")
SETTINGS = os.path.join(G, "settings.json")
PRIORITY = os.path.join(G, "priority.json")
TASK_MODELS = os.path.join(G, "task-models.json")
TASK_EFFORT = os.path.join(G, "task-effort.json")
TASK_STEPS = os.path.join(G, "task-steps.json")	# max steps per task (agent.py --max-steps)
PROJECTS_FILE = os.path.join(G, "projects.json")
TASK_PROJECTS = os.path.join(G, "task-projects.json")
CHAT_RUNS = {}
CHAT_LOCKS = {}
RUN_PROCS = {}
FREELLM_CACHE = {"source":"FreeLLMAPI non configurato","updated":None,"usage":"n/d","benchmark":"n/d"}
CHAT_MASTER = {}
API_STATUS_CACHE = {"at":0,"ids":None,"source":""}
PROJECTS_CACHE = {"at":0,"projects":None}
STEPS_DEFAULT, STEPS_MIN, STEPS_MAX = 25, 5, 80
LIMITS = os.path.join(HERE, "model-limits.json")
QUEUE = os.path.join(HERE, "queue.sh")
KEY_NAME = "llm"

def api_secret():
    key = (kr.get_key(KEY_NAME) if kr else "") or os.environ.get("AGENT_API_KEY", "")
    path = os.environ.get("AGENT_API_KEY_FILE", "")
    if not key and path:
        try:
            with open(path) as f: key = f.read().strip()
        except OSError: pass
    return key

CLIS = {	# subscription CLIs (agent.py knows how to call them)
    "claude": {"cmd": "claude", "label": "Claude Code"},
    "codex": {"cmd": "codex", "label": "Codex CLI"},
    "gemini": {"cmd": "gemini", "label": "Gemini CLI"},
    "vibe": {"cmd": "vibe", "label": "Mistral Vibe"},
}
DEFAULTS = {"title": "Agent Dashboard", "refresh_s": 3, "theme": "dark", "judge": "", "parallel": 3, "codex_in_team": False, "fallback": ["cli:codex", "cli:claude"],
            "api_fallback": {"enabled": True, "cooldowns": 8, "order": ["cli:vibe", "cli:codex", "cli:claude"]},
            "cli_fallback_workdir": "",
            "workdir": "", "judge_cli_enabled": False, "cli": {k: {"enabled": False, "cmd": v["cmd"]} for k, v in CLIS.items()}}
# default pinned projects: only those whose folder is given in the environment
# (the owner's list lives in settings.json "pinned_projects")
PINNED_PROJECTS = [
    {"name": n, "path": os.environ[e]}
    for n, e in (("oneplus2-mainline", "AGENT_ROOT_ONEPLUS2"), ("ztOS", "AGENT_ROOT_ZTOS"),
                 ("agent-dashboard", "AGENT_ROOT_DASHBOARD")) if os.environ.get(e)
]


def read(path, limit=None):
    try:
        with open(path, errors="replace") as f:
            return f.read(limit) if limit else f.read()
    except OSError:
        return ""


def read_json(path, default):
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def write_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(value, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def settings():
    s = json.loads(json.dumps(DEFAULTS))
    for k, v in read_json(SETTINGS, {}).items():
        if k == "cli" and isinstance(v, dict):
            for c, cv in v.items():
                if c in s["cli"] and isinstance(cv, dict):
                    s["cli"][c].update({x: cv[x] for x in ("enabled", "cmd") if x in cv})
        else:
            s[k] = v
    if "project_roots" not in read_json(SETTINGS, {}):
        s["project_roots"] = [x for x in os.environ.get("AGENT_PROJECT_ROOTS", "").split(os.pathsep) if x]
    if "work_roots" not in read_json(SETTINGS, {}):
        s["work_roots"] = [x for x in os.environ.get("AGENT_EXTRA_ROOTS", "").split(os.pathsep) if x]
    if "remote_hosts" not in read_json(SETTINGS, {}):
        s["remote_hosts"] = [x for x in os.environ.get("AGENT_SSH_HOSTS", "").replace(",", " ").split() if x]
    return s


def workdir():
    return os.path.expanduser(settings().get("workdir") or os.environ.get("AGENT_WORKDIR") or ROOT)


def done_set():
    return {int(n) for n in re.findall(r"(?m)^\s*FATTO\s+(\d+)\s*$", read(STATO))}


def procs():
    """Command lines of the running agent and queue processes."""
    out = []
    for c in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(c, "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if "agent.py" in cmd or "queue.sh" in cmd or "cli-run.sh" in cmd:
            out.append(cmd)
    return out


def task_files():
    items = []
    for p in glob.glob(os.path.join(TASKS, "*.md")):
        name = os.path.basename(p)[:-3]
        m = re.match(r"(\d+)", name)
        if m:
            items.append((int(m.group(1)), name, p))
    return sorted(items)


def title_of(text, name):
    first = text.split("\n", 1)[0].lstrip("# ").strip()
    return first or name


def log_events(name):
    """The runner's per-step lines for a task. Repo tasks (cli-run.sh worktree)
    only write their transcript to cli-out/<name>/agent.jsonl: same schema, and
    it is used whenever it is newer than logs/<name>.jsonl."""
    ev = []
    main = os.path.join(LOGS, name + ".jsonl")
    alt = os.path.join(G, "cli-out", name, "agent.jsonl")
    text = read(main)
    if os.path.exists(alt) and (not os.path.exists(main) or os.path.getmtime(alt) > os.path.getmtime(main)):
        text = read(alt)
    for line in text.splitlines():
        try:
            ev.append(json.loads(line))
        except ValueError:
            pass
    return ev


def reports_of(text):
    paths = []
    for p in re.findall(r"`([^`\s]+)`", text):
        full = os.path.abspath(os.path.expanduser(p))
        if not p.endswith("/") and (full + "/").startswith(G + "/") and p not in paths:
            paths.append(p)
    out = []
    for p in paths:
        full = os.path.expanduser(p)
        out.append({"path": p, "exists": os.path.exists(full),
                    "discarded": os.path.exists(full + ".scartato"),
                    "text": read(full, 20000) or read(full + ".scartato", 20000)})
    return out


def review_of(name):
    r = read(os.path.join(REVIEW, name + ".md"), 20000)
    c = os.path.exists(os.path.join(REVIEW, name + ".claude.md"))
    verdict = r.split("\n", 1)[0].strip() if r else ("in attesa del giudice" if c else "")
    return {"verdict": verdict, "text": r, "claude": c}


def verdict_kind(v):
    v = (v or "").upper()
    for k in ("SCARTATO", "CORRETTO", "OK"):
        if k in v:
            return k
    return ""


def is_running(name, pr):
    return any(re.search(r"(agent\.py|cli-run\.sh) .*tasks/%s\.md" % re.escape(name), c) for c in pr)


def summary(num, name, path, done, running, prio, execs):
    text = read(path)
    ev = log_events(name)
    task_mtime = os.path.getmtime(path)
    log_paths = [os.path.join(LOGS, name + ext) for ext in (".out", ".jsonl")]
    repo_transcript = os.path.join(G, "cli-out", name, "agent.jsonl")
    if os.path.exists(repo_transcript):
        log_paths.append(repo_transcript)
    log_mtimes = [os.path.getmtime(p) for p in log_paths if os.path.exists(p)]
    # sent back after it ran: Riprova / correction / rework touch the task file
    queued_repeat = bool(log_mtimes) and task_mtime > max(log_mtimes)
    repeated = queued_repeat or bool(re.search(
        r"(?m)^## (Correzione del proprietario|Revisione precedente|Revisione di Claude)", text))
    models, tokens, times = {}, 0, []
    for e in ev:
        if "msg" in e:
            m = e.get("picked") or e.get("model") or "?"
            models[m] = models.get(m, 0) + 1
            tokens += ((e.get("usage") or {}).get("total_tokens") or 0)
        if e.get("t"):
            times.append(e["t"])
    out_tail = read(os.path.join(LOGS, name + ".out"))[-3000:]
    parkf = os.path.join(LOGS, name + ".parked")
    parked = False
    if os.path.exists(parkf):
        try:
            parked = time.time() - float(read(parkf).strip() or 0) < 7200
        except ValueError:
            parked = True
    if running:
        state = "in corso"
    elif num in done:
        state = "fatto"
    elif parked:
        state = "fermo"	# parked by the watchdog (task 228)
    elif queued_repeat:
        state = "in coda"
    elif ev or out_tail:
        state = "fermo"	# ran, ended without finishing (step limit, errors)
    else:
        state = "in coda"
    logf = os.path.join(LOGS, name + ".jsonl")
    if not times and os.path.exists(logf):
        times = [os.path.getctime(logf), os.path.getmtime(logf)]
    rv = review_of(name)
    reviewing = running and any(e.get("review") for e in ev[-30:])
    wait = None
    if running:
        learned = read_json(os.path.join(LOGS, "model-limits.learned.json"), {})
        m = str(execs.get(str(num), "")).replace("api:", "").lower()
        if not m or m == "auto":
            m = str((ev[-1].get("picked") or ev[-1].get("model") or "") if ev else "").lower()
        until = ((learned.get(m) or {}).get("until") or 0) if m else 0
        if until and until > time.time():
            wait = {"model": m, "until": until}
    category_match = re.search(r"(?im)^\s*(?:categoria|category)\s*:\s*(.+)$", text)
    tpm_task = sum(((e.get("usage") or {}).get("total_tokens") or 0)
                   for e in ev if e.get("t") and time.time() - e["t"] < 60)
    last_t = max(times) if times else (max(log_mtimes) if log_mtimes else 0)
    stale = bool(running and last_t and time.time() - last_t > 900)
    return {"num": num, "name": name, "title": title_of(text, name), "category": category_match.group(1).strip() if category_match else "nuovo", "mtime": task_mtime, "state": state, "wait": wait,
            "parked": parked, "tpm_task": tpm_task, "stale": stale,
            "models": models, "tokens": tokens, "steps": sum(models.values()),
            "start": min(times) if times else None, "end": max(times) if times else None,
            "verdict": rv["verdict"], "kind": verdict_kind(rv["verdict"]),
            "discarded": any(r["discarded"] for r in reports_of(text)),
            "reviewing": reviewing, "repeated": bool(repeated and state in ("in coda", "in corso")),
            "prio": int(prio.get(str(num), 1)), "exec": execs.get(str(num), "auto"),
            "last_model": next((e.get("picked") or e.get("model") for e in reversed(ev) if e.get("msg")), ""),
            "max_steps": int(read_json(TASK_STEPS, {}).get(str(num), STEPS_DEFAULT)),
            "effort": read_json(TASK_EFFORT, {}).get(str(num), "")}


def all_jobs():
    done, pr = done_set(), procs()
    prio, execs = read_json(PRIORITY, {}), read_json(TASK_MODELS, {})
    return [summary(num, name, path, done, is_running(name, pr), prio, execs)
            for num, name, path in task_files()]


def tpm_now():
    now, used = time.time(), 0
    for line in read(os.path.join(LOGS, "tpm.ledger")).splitlines():
        parts = line.split()
        try:
            if now - float(parts[0]) < 60:
                used += int(parts[1])
        except (ValueError, IndexError):
            pass
    return used


def detail(num):
    prio, execs = read_json(PRIORITY, {}), read_json(TASK_MODELS, {})
    for n, name, path in task_files():
        if n == num:
            text = read(path)
            project_status = None
            project_key = read_json(TASK_PROJECTS, {}).get(str(n), "")
            if project_key:
                match = next((p for p in project_list() if project_key in (p["id"], p["name"], os.path.basename(p["path"]))), None)
                if match: project_status = {"name":match["name"], "git":match["git"]}
            return {"summary": summary(n, name, path, done_set(), is_running(name, procs()), prio, execs),
                    "project": project_status,
                    "text": text, "events": log_events(name)[-400:],
                    "reports": reports_of(text), "review": review_of(name),
                    "out": read(os.path.join(LOGS, name + ".out"))[-4000:]}
    return None


QUALITY = {"OK": 1.0, "CORRETTO": 0.6, "SCARTATO": 0.0}


def analytics():
    """Per model: steps, tokens, tasks, and a quality score from the reviews
    (OK 1, CORRETTO 0.6, SCARTATO 0; a discarded report counts SCARTATO),
    each task's verdict shared among its models by their share of steps."""
    per, days = {}, {}
    for j in all_jobs():
        tot = sum(j["models"].values()) or 1
        kind = "SCARTATO" if j["discarded"] else j["kind"]
        for m, n in j["models"].items():
            if m in ("?", "auto"):
                continue
            d = per.setdefault(m, {"model": m, "steps": 0, "tokens": 0, "tasks": 0,
                                   "w": 0.0, "q": 0.0, "OK": 0, "CORRETTO": 0, "SCARTATO": 0})
            share = n / tot
            d["steps"] += n
            d["tokens"] += int(j["tokens"] * share)
            d["tasks"] += 1
            if kind:
                d["w"] += share
                d["q"] += share * QUALITY[kind]
                if share >= 0.5 or len(j["models"]) == 1:
                    d[kind] += 1
        if j["end"]:
            day = time.strftime("%Y-%m-%d", time.localtime(j["end"]))
            days[day] = days.get(day, 0) + j["tokens"]
    rows = []
    for d in per.values():
        d["quality"] = round(d["q"] / d["w"], 3) if d["w"] else None
        d["judged"] = round(d["w"], 1)
        d["tok_per_step"] = round(d["tokens"] / d["steps"]) if d["steps"] else 0
        del d["w"], d["q"]
        rows.append(d)
    rows.sort(key=lambda d: (d["quality"] is None, -(d["quality"] or 0), -d["steps"]))
    return {"models": rows, "days": sorted(days.items())[-14:]}


_cli_cache = {"t": 0, "v": {}}


def cli_status():
    """Which subscription CLIs are installed (path and version)."""
    if time.time() - _cli_cache["t"] < 60:
        return _cli_cache["v"]
    s, out = settings(), {}
    for k, meta in CLIS.items():
        cmd = s["cli"][k]["cmd"] or meta["cmd"]
        path = shutil.which(cmd)
        ver = ""
        if path:
            try:
                ver = (subprocess.run([path, "--version"], capture_output=True, text=True,
                                      timeout=5).stdout.strip().splitlines() or ["?"])[0][:60]
            except (OSError, subprocess.SubprocessError):
                ver = "?"
        out[k] = {"label": meta["label"], "cmd": cmd, "path": path or "", "version": ver,
                  "enabled": bool(s["cli"][k]["enabled"])}
    _cli_cache.update(t=time.time(), v=out)
    return out


def _refresh_api_status():
    global API_STATUS_CACHE
    if time.time()-API_STATUS_CACHE["at"]<=60: return
    ids=None; chat=set(); source=""
    try:
        from urllib.parse import urlsplit
        configured=settings().get("freellm_endpoint","").strip().rstrip("/")
        api_base=(configured if configured.endswith("/v1") else configured+"/v1") if configured else ""
        url=(api_base+"/models?execution_status=ready") if configured else os.environ.get("AGENT_API_URL","http://127.0.0.1:8080/v1/chat/completions").replace("/chat/completions","/models?execution_status=ready")
        key=api_secret()
        req=urllib.request.Request(url,headers={"Authorization":"Bearer "+key} if key else {})
        with urllib.request.urlopen(req,timeout=3) as response: catalog=json.loads(response.read(1_000_000))
        ready=[x for x in catalog.get("data",[]) if isinstance(x,dict) and x.get("execution_status")=="ready" and x.get("available") and str(x.get("id")) not in ("auto","fusion")]
        ids={str(x.get("id")) for x in ready if "tools" in (x.get("supported_parameters") or [])}
        chat={str(x.get("id")) for x in ready if "tools" not in (x.get("supported_parameters") or [])}; source="catalogo live"
    except Exception: pass
    API_STATUS_CACHE={"at":time.time(),"ids":ids,"chat":chat,"source":source}


def api_models():
    models=read_json(LIMITS, {}).get("prefer", [])
    rank=[m for m in settings().get("model_priority",[]) if m in models]
    base=rank+[m for m in models if m not in rank]
    _refresh_api_status()
    live=(API_STATUS_CACHE.get("ids") or set())|(API_STATUS_CACHE.get("chat") or set())
    return base+[m for m in sorted(live) if m not in base]


QUOTA = {"at": 0, "busy": False, "data": {}}
WINDOW_NAMES = {300: "5 ore", 10080: "settimana", 43200: "30 giorni"}


def _quota_entry(d):
    """One codexbar usage entry -> dashboard quota dict (windows/plan/pace)."""
    try:
        u = d.get("usage") or {}
        wins = []
        for k in ("primary", "secondary", "tertiary"):
            w = u.get(k)
            if isinstance(w, dict) and w.get("usedPercent") is not None:
                wins.append({"label": WINDOW_NAMES.get(w.get("windowMinutes"), str(w.get("windowMinutes") or "") + " min"),
                             "pct": int(w["usedPercent"]), "resets": w.get("resetsAt") or ""})
        if wins:
            pace = ((d.get("pace") or {}).get("secondary") or {}).get("summary", "")
            return {"windows": wins, "plan": u.get("loginMethod") or "", "pace": pace, "at": time.time()}
    except (AttributeError, TypeError, ValueError):
        pass
    return None


def _read_plan_quota():
    """Plan usage of the subscription CLIs from codexbar (percent and reset only:
    the account e-mail it also returns is not kept). Also written to
    AGENT_DATA/cli-quota.json for queue.sh (a plan at 100% = CLI at its limit).
    vibe has no codexbar support on Linux: tools/helper-agent/vibe-quota.py emits
    the same codexbar schema from the CLI (or ~/.config/vibe/quota.json)."""
    vibe_quota = os.environ.get("AGENT_VIBE_QUOTA") or os.path.join(
        os.path.dirname(os.path.abspath(G)), "tools", "helper-agent", "vibe-quota.py")
    out, exe = {}, shutil.which("codexbar")
    for name in ("codex", "claude", "gemini", "vibe"):
        if not exe and name != "vibe":
            break
        try:
            if name == "vibe":
                r = subprocess.run([sys.executable, vibe_quota], capture_output=True, text=True, timeout=60)
            else:
                r = subprocess.run([exe, "usage", "--provider", name, "--json"], capture_output=True, text=True, timeout=60)
            d = json.loads(r.stdout)[0]
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired, KeyError):
            continue
        entry = _quota_entry(d)
        if entry:
            out[name] = entry
    if not out:
        # no codexbar in the container: the plans live on the clients — ask the
        # remote worker on each configured host (router) for the quotas
        for host in (settings().get("remote_hosts") or []):
            try:
                r = subprocess.run(
                    ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                     "-o", "StrictHostKeyChecking=yes", "-i", os.path.join(G, "ssh_key"),
                     "-o", "UserKnownHostsFile=" + os.path.join(G, "known_hosts"), str(host),
                     'sh -c "python3 /opt/agent-dashboard/remote-worker.py 2>/dev/null || exec python3 $HOME/agent-dashboard/remote-worker.py"'],
                    input=json.dumps({"op": "quota"}), capture_output=True, text=True, timeout=90)
                q = (json.loads(r.stdout) or {}).get("quota") or {}
                for name, d in q.items():
                    if name not in out and isinstance(d, dict):
                        entry = _quota_entry(d)
                        if entry:
                            out[name] = entry
            except (OSError, ValueError, subprocess.TimeoutExpired):
                continue
    QUOTA.update(at=time.time(), busy=False, data=out)
    try:
        write_json(os.path.join(G, "cli-quota.json"), out)
    except OSError:
        pass


def plan_quota():
    if time.time() - QUOTA["at"] > 300 and not QUOTA["busy"]:
        QUOTA["busy"] = True
        threading.Thread(target=_read_plan_quota, daemon=True).start()
    return QUOTA["data"]


CLI_LIVE_CACHE = {"at": 0, "busy": False, "data": {}}


def cli_usage_from_logs():
    """Per CLI: total tokens and tokens in the last minute, from logs/*.jsonl.
    Events without a timestamp count as recent when their file changed in the
    last minute (cli-chat.py stamps only the first/last event of a CLI run)."""
    usage = {n: 0 for n in CLIS}; tpm = {n: 0 for n in CLIS}; has = {n: False for n in CLIS}
    now = time.time()
    for fp in glob.glob(os.path.join(LOGS, "*.jsonl")):
        try:
            mt = os.path.getmtime(fp)
        except OSError:
            continue
        recent_file = now - mt < 60
        for line in read(fp).splitlines():
            try:
                e = json.loads(line)
                model = str(e.get("model", e.get("executor", ""))).lower()
                n = next((x for x in CLIS if x in model), None)
                if n and isinstance(e.get("usage"), dict) and e["usage"].get("total_tokens") is not None:
                    t = int(e["usage"].get("total_tokens") or 0)
                    usage[n] += t
                    has[n] = True
                    et = e.get("t")
                    if (isinstance(et, (int, float)) and now - et < 60) or (et is None and recent_file):
                        tpm[n] += t
            except (ValueError, TypeError):
                pass
    return usage, tpm, has


def cli_busy_local():
    """{cli name: [task names]} currently running through cli-run.sh here."""
    out = {n: [] for n in CLIS}
    for c in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            args = open(c, "rb").read().split(b"\0")
        except OSError:
            continue
        for i, a in enumerate(args):
            if a.endswith(b"cli-run.sh") and i + 2 < len(args):
                tok = args[i + 2].decode(errors="replace").split("@")[0]
                if tok in out:
                    task = args[i + 1].decode(errors="replace")
                    out[tok].append(os.path.basename(task)[:-3] if task.endswith(".md") else task)
    return out


def _remote_status(host, timeout=45):
    """op=status of the remote worker on an SSH client: which CLIs are
    installed there, how many of their processes are running (sessions),
    account/plan from codexbar (no e-mail is read), plan quotas."""
    try:
        r = subprocess.run(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
             "-o", "StrictHostKeyChecking=yes", "-i", os.path.join(G, "ssh_key"),
             "-o", "UserKnownHostsFile=" + os.path.join(G, "known_hosts"), "--", host,
             'sh -c "python3 /opt/agent-dashboard/remote-worker.py 2>/dev/null || exec python3 $HOME/agent-dashboard/remote-worker.py"'],
            input=json.dumps({"op": "status"}), capture_output=True, text=True, timeout=timeout)
        d = json.loads(r.stdout[:200000] or "{}")
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def _build_cli_clients():
    s = settings()
    usage, tpm, has = cli_usage_from_logs()
    busy = cli_busy_local()
    lim = read_json(os.path.join(G, "cli-limits.json"), {})
    now = time.time()
    q = plan_quota()
    hosts = [h for h in (s.get("remote_hosts") or []) if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(h))]
    remote = {h: _remote_status(h) for h in hosts}
    local = cli_status()
    out = {}
    for name, meta in CLIS.items():
        locs = [{"where": "locale", "path": local.get(name, {}).get("path", ""),
                 "version": local.get(name, {}).get("version", ""),
                 "enabled": bool(s["cli"][name]["enabled"])}]
        vibe_file = False
        for h in hosts:
            rd = remote.get(h) or {}
            c = (rd.get("clis") or {}).get(name) or {}
            vibe_file = vibe_file or bool(rd.get("vibe_quota_file"))
            locs.append({"where": "ssh", "host": h, "remote_host": rd.get("host", ""),
                         "user": rd.get("user", ""), "reachable": bool(rd.get("host")),
                         "path": c.get("path", ""), "version": c.get("version", ""),
                         "sessions": c.get("sessions", 0)})
        qd = q.get(name)
        until = float(lim.get("cli:" + name, 0) or 0)
        out[name] = {"label": meta["label"], "cmd": s["cli"][name]["cmd"] or meta["cmd"],
                     "locations": locs, "account": (qd or {}).get("plan", ""), "quota": qd,
                     "tokens": usage[name], "tok_min": tpm[name], "has_usage": has[name],
                     "limited_until": until if until > now else 0,
                     "running": busy.get(name, []), "vibe_quota_file": vibe_file}
    return {"at": now, "hosts": hosts, "clients": out}


def _refresh_cli_clients():
    try:
        CLI_LIVE_CACHE["data"] = _build_cli_clients()
    finally:
        CLI_LIVE_CACHE["at"] = time.time()
        CLI_LIVE_CACHE["busy"] = False


def cli_clients():
    """Live view of the subscription CLI clients: local and per SSH host."""
    if CLI_LIVE_CACHE["data"] and time.time() - CLI_LIVE_CACHE["at"] < 60:
        return CLI_LIVE_CACHE["data"]
    if not CLI_LIVE_CACHE["data"]:
        _refresh_cli_clients()      # first call: fill the cache now
    elif not CLI_LIVE_CACHE["busy"]:
        CLI_LIVE_CACHE["busy"] = True
        threading.Thread(target=_refresh_cli_clients, daemon=True).start()
    return CLI_LIVE_CACHE["data"] or {"at": 0, "hosts": [], "clients": {}}


def model_inventory():
    s=settings(); usage={n:0 for n in CLIS}; has_usage={n:False for n in CLIS}; caps=s.get("cli_limits",{})
    for fp in glob.glob(os.path.join(LOGS,"*.jsonl")):
        for line in read(fp).splitlines():
            try:
                e=json.loads(line); model=str(e.get("model",e.get("executor",""))).lower(); n=next((x for x in CLIS if x in model),None)
                if n and isinstance(e.get("usage"),dict) and e["usage"].get("total_tokens") is not None:
                    usage[n] += int(e["usage"].get("total_tokens") or 0); has_usage[n]=True
            except (ValueError,TypeError): pass
    _refresh_api_status()
    result=[]
    avoid=[str(x) for x in read_json(LIMITS,{}).get("avoid_prefix",[])]
    for m in api_models():
        if any(m.startswith(p) for p in avoid):
            state,reason="esclusa","in avoid_prefix di model-limits.json (inventava dati)"
        elif API_STATUS_CACHE["ids"] is not None and m not in API_STATUS_CACHE["ids"]:
            if m in (API_STATUS_CACHE.get("chat") or set()):
                state,reason="chat","solo chat: il gateway non riporta 'tools' tra i supported_parameters (gli agenti non la scelgono)"
            else:
                state,reason="non disponibile","assente dal catalogo ready FreeLLMAPI"
        else: state,reason="disponibile",API_STATUS_CACHE["source"] or "priorità configurata; verifica al fallback"
        result.append({"id":m,"kind":"API","state":state,"reason":reason,"used":None,"limit":None})
    for name,c in cli_status().items():
        if not c.get("enabled"): state,reason="non disponibile","CLI disattivata"
        elif not c.get("path"): state,reason="non disponibile","eseguibile non trovato"
        elif float(read_json(os.path.join(G,"cli-limits.json"),{}).get("cli:"+name,0) or 0)>time.time():
            # written by cli-run.sh when the CLI stopped for usage limits
            until=float(read_json(os.path.join(G,"cli-limits.json"),{})["cli:"+name])
            state,reason="al limite","limite d'uso raggiunto, riprova dopo le "+time.strftime("%H:%M",time.localtime(until))
        else: state,reason="disponibile","CLI attiva; quota n/d"
        limit=int(caps.get(name,{}).get("tokens",0) or 0); percent=int(caps.get(name,{}).get("percent",0) or 0)
        effective=limit*percent//100 if limit and percent else limit
        if percent and not limit: state,reason="n/d","percentuale senza tetto token di riferimento"
        elif effective and not has_usage[name] and state!="al limite": state,reason="n/d","usage assente: CLI esclusa finché il limite è attivo"
        elif effective and usage[name]>=effective: state,reason="al limite","tetto token/percentuale raggiunto"
        q=plan_quota().get(name)
        if q and state in ("disponibile","n/d"):
            top=max(q["windows"],key=lambda w:w["pct"])
            if top["pct"]>=100: state,reason="al limite","piano esaurito ("+top["label"]+"), si azzera "+top["resets"][:16].replace("T"," ")
            else: reason="piano "+(q["plan"]+" · " if q["plan"] else "")+" · ".join(w["label"]+" "+str(w["pct"])+"%" for w in q["windows"])
        result.append({"id":"cli:"+name,"kind":"CLI","state":state,"reason":reason,"quota":q,"used":usage[name] if has_usage[name] else "n/d","limit":(str(effective)+" token") if effective else (str(percent)+"% senza base") if percent else "n/d"})
    return result


def git_info(wd=None):
    wd = wd or workdir()

    def g(*args):
        try:
            r = subprocess.run(["git", "-C", wd, *args], capture_output=True, text=True, timeout=5)
            return r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""
    top = g("rev-parse", "--show-toplevel")
    if not top:
        return {"repo": False, "dir": wd}
    remote = re.sub(r"//[^/@]+@", "//", g("remote", "get-url", "origin"))	# no credentials
    upstream = g("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    sync = {"upstream": upstream, "ahead": None, "behind": None}
    if upstream:
        counts = g("rev-list", "--left-right", "--count", "HEAD...@{upstream}").split()
        if len(counts) == 2:
            sync.update(ahead=int(counts[0]), behind=int(counts[1]))
    log = []
    for line in g("log", "-8", "--pretty=format:%h\x1f%s\x1f%ct\x1f%an").splitlines():
        h, s, t, a = (line.split("\x1f") + ["", "", "0", ""])[:4]
        log.append({"hash": h, "subject": s, "t": int(t or 0), "author": a})
    dirty = [l for l in g("status", "--porcelain").splitlines() if l.strip()]
    forgejo_host=re.sub(r"^https?://", "", settings().get("forgejo_url","").strip().lower()).split("/",1)[0]
    provider = "Forgejo" if "forgejo" in remote.lower() or (forgejo_host and forgejo_host in remote.lower()) else "GitHub" if "github.com" in remote.lower() else "Git remoto"
    branch = g("branch", "--show-current")
    agent_working = branch.startswith("agent/")
    base_branch = g("symbolic-ref", "--short", "refs/remotes/origin/HEAD").replace("origin/", "") or "main"
    if agent_working:
        base_branch = g("branch", "--list", base_branch).strip().lstrip("* ") or base_branch
    return {"repo": True, "dir": wd, "name": os.path.basename(top), "branch": branch,
            "base_branch": base_branch, "agent_working": agent_working,
            "remote": remote, "provider": provider, "sync": sync, "log": log, "dirty": len(dirty), "commits": int(g("rev-list", "--count", "HEAD") or 0)}


def key_hint():
    if not kr:
        return {"available": False, "hint": ""}
    try: k = kr.get_key(KEY_NAME) or ""
    except OSError: return {"available": False, "hint": ""}
    return {"available": True, "hint": ("••••" + k[-4:]) if k else ""}


def queue_running():
    return any("queue.sh" in c for c in procs())


def start_queue():
    if queue_running():
        return "coda già attiva"
    log = os.path.join(LOGS, "queue-dash-%d.log" % int(time.time()))
    subprocess.Popen(["setsid", "nohup", "bash", QUEUE, str(settings().get("parallel", 3))], cwd=ROOT, env={**os.environ, "AGENT_DATA": G, "AGENT_EXTRA_ROOTS": os.pathsep.join(settings().get("work_roots", []))},
                     stdout=open(log, "w"), stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    return "coda avviata"


def set_task(num, prio=None, exe=None, effort=None):
    if prio is not None:
        p = read_json(PRIORITY, {})
        p[str(num)] = max(0, min(2, int(prio)))
        write_json(PRIORITY, p)
    if exe is not None:
        e = read_json(TASK_MODELS, {})
        if exe in ("", "auto"):
            e.pop(str(num), None)
        else:
            e[str(num)] = re.sub(r"[^\w.:/@+-]", "", str(exe))[:120]
        write_json(TASK_MODELS, e)
    if effort is not None:
        e = read_json(TASK_EFFORT, {})
        if effort in ("", "default", None): e.pop(str(num), None)
        else: e[str(num)] = effort
        write_json(TASK_EFFORT, e)


def new_task(title, body, prio=1, exe="auto", project=""):
    nums = [n for n, _, _ in task_files()]
    num = (max(nums) + 1) if nums else 1
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "compito"
    path = os.path.join(TASKS, "%02d-%s.md" % (num, slug))
    with open(path, "w") as f:
        f.write("# Compito %d — %s\n%s\n" % (num, title.strip(), body.strip()))
    set_task(num, prio, exe)
    if project:
        projects=project_list()
        canonical=next((p["id"] for p in projects if project in (p["id"],p["name"])),"")
        if canonical:
            mapping=read_json(TASK_PROJECTS,{})
            mapping[str(num)]=next(p["name"] for p in projects if p["id"]==canonical)
            write_json(TASK_PROJECTS,mapping)
    PROJECTS_CACHE.update(at=0, projects=None)
    return num, start_queue()


def correct(num, text):
    """The owner's correction: appended to the task, the task is run again."""
    for n, name, path in task_files():
        if n == num:
            with open(path, "a") as f:
                f.write("\n\n## Correzione del proprietario (%s)\n%s\n"
                        % (time.strftime("%Y-%m-%d %H:%M"), text.strip()))
            keep = [l for l in read(STATO).splitlines()
                    if not re.match(r"^\s*FATTO\s+%d\s*$" % num, l)]
            with open(STATO, "w") as f:
                f.write("\n".join(keep) + "\n")
            return start_queue()
    return "compito non trovato"


def force_restart(num):
    """Kill a task's runner and send the task back to the queue. cli-run.sh
    closes a killed repo task as SCARTATO (writes FATTO, parks the work in a
    -violazione branch, cleans the worktree), so the FATTO line is removed and
    the task file touched here: a serving queue picks it up within ~60 s."""
    for n, name, path in task_files():
        if n != num:
            continue
        if not is_running(name, procs()):
            return "il compito non è in corso"
        pat = re.compile(r"(agent\.py|cli-run\.sh) .*tasks/%s\.md" % re.escape(name))
        pids = []
        for c in glob.glob("/proc/[0-9]*/cmdline"):
            try:
                with open(c, "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
                if pat.search(cmd):
                    pids.append(int(c.split("/")[2]))
            except (OSError, ValueError):
                continue
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if pids:
            time.sleep(5)
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)  # still alive: force
                except OSError:
                    pass
        keep = [l for l in read(STATO).splitlines()
                if not re.match(r"^\s*FATTO\s+%d\s*$" % num, l)]
        with open(STATO, "w") as f:
            f.write("\n".join(keep) + "\n")
        os.utime(path)  # new mtime: pending.py serves it again at once
        start_queue()
        return "terminato (%d processi): la coda lo rilancia" % len(pids)
    return "compito non trovato"


def kill_task(num):
    """Kill a task's runner and delete the task: the file is moved to
    gemini/trash/<name>.md (versioned if it already exists) and the FATTO
    line is removed, so the task disappears from the queue for good."""
    for n, name, path in task_files():
        if n != num:
            continue
        pat = re.compile(r"(agent\.py|cli-run\.sh) .*tasks/%s\.md" % re.escape(name))
        pids = []
        for c in glob.glob("/proc/[0-9]*/cmdline"):
            try:
                with open(c, "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
                if pat.search(cmd):
                    pids.append(int(c.split("/")[2]))
            except (OSError, ValueError):
                continue
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if pids:
            time.sleep(5)
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        keep = [l for l in read(STATO).splitlines()
                if not re.match(r"^\s*FATTO\s+%d\s*$" % num, l)]
        with open(STATO, "w") as f:
            f.write("\n".join(keep) + "\n")
        trash = os.path.join(G, "trash")
        os.makedirs(trash, exist_ok=True)
        dest = os.path.join(trash, name + ".md")
        if os.path.exists(dest):
            base, ext = os.path.splitext(dest)
            i = 1
            while os.path.exists("%s.%d%s" % (base, i, ext)):
                i += 1
            dest = "%s.%d%s" % (base, i, ext)
        os.rename(path, dest)
        return "terminato (%d processi) e cestinato in trash/%s" % (len(pids), os.path.basename(dest))
    return "compito non trovato"


def retry(num, exe=None, steps=None):
    """Run a task again as it is (stopped, failed or done), optionally with
    another executor and step limit. No note is added to the task."""
    for n, name, path in task_files():
        if n != num:
            continue
        if is_running(name, procs()):
            return "il compito è già in corso"
        set_task(num, exe=exe)
        if steps not in (None, ""):
            st = read_json(TASK_STEPS, {})
            st[str(num)] = max(STEPS_MIN, min(STEPS_MAX, int(steps)))
            write_json(TASK_STEPS, st)
        keep = [l for l in read(STATO).splitlines()
                if not re.match(r"^\s*FATTO\s+%d\s*$" % num, l)]
        with open(STATO, "w") as f:
            f.write("\n".join(keep) + "\n")
        # a new mtime lets a running queue start it again in the same run
        try:
            os.utime(path)
        except OSError:
            # foreign-owned/read-only task file: ask the queue to retry anyway
            # through the watchdog restart file
            try:
                with open(os.path.join(LOGS, ".watchdog-restart"), "a") as f:
                    f.write(name + "\n")
            except OSError:
                pass
        parkf = os.path.join(LOGS, name + ".parked")
        if os.path.exists(parkf):
            os.remove(parkf)	# "Riprova" lifts a watchdog park (task 228)
        res = start_queue()
        return "in coda: parte appena c'è un posto libero" if res == "coda già attiva" else res
    return "compito non trovato"


def save_settings(body):
    s = settings()
    for k in ("title", "theme", "judge", "workdir", "freellm_endpoint", "freellm_model", "forgejo_url"):
        if k in body:
            s[k] = str(body[k])[:300]
    if "project_roots" in body:
        roots = []
        for root in body["project_roots"] if isinstance(body["project_roots"], list) else []:
            p = os.path.realpath(os.path.expanduser(str(root)))
            if os.path.isdir(p) and p not in roots: roots.append(p)
        s["project_roots"] = roots[:20]
    if "pinned_projects" in body and isinstance(body["pinned_projects"],list):
        pins=[]
        for item in body["pinned_projects"][:20]:
            if not isinstance(item,dict): continue
            name=str(item.get("name","")).strip()[:100]; path=os.path.realpath(os.path.expanduser(str(item.get("path",""))))
            if name and path and path not in {x["path"] for x in pins}: pins.append({"name":name,"path":path})
        s["pinned_projects"]=pins
    if "work_roots" in body:
        roots=[]
        for root in body["work_roots"] if isinstance(body["work_roots"],list) else []:
            p=os.path.realpath(os.path.expanduser(str(root)))
            if os.path.isdir(p) and p not in roots: roots.append(p)
        s["work_roots"]=roots[:20]
    if "remote_hosts" in body:
        values=body["remote_hosts"] if isinstance(body["remote_hosts"],list) else []
        s["remote_hosts"]=[x for x in (re.sub(r"[^A-Za-z0-9_.-]","",str(v))[:80] for v in values) if x][:50]
    if "project_excludes" in body:
        s["project_excludes"] = [str(x)[:200] for x in body["project_excludes"][:100]] if isinstance(body["project_excludes"], list) else []
    if "project_depth" in body: s["project_depth"] = max(1, min(12, int(body["project_depth"])))
    if "claude_send_enabled" in body and body.get("_local_authorized"):
        s["claude_send_enabled"] = bool(body["claude_send_enabled"])
    if "judge_cli_enabled" in body and body.get("_local_authorized"):
        s["judge_cli_enabled"] = bool(body["judge_cli_enabled"])
    if "model_priority" in body:
        s["model_priority"] = [str(x)[:150] for x in body["model_priority"][:100]]
    for k in ("cli_token_limit", "cli_percent_limit"):
        if k in body: s[k]=max(0,min(100000000,int(body[k] or 0)))
    if "cli_limits" in body and isinstance(body["cli_limits"],dict):
        s["cli_limits"]={c:{"tokens":max(0,int(v.get("tokens",0) or 0)),"percent":max(0,min(100,int(v.get("percent",0) or 0)))} for c,v in body["cli_limits"].items() if c in CLIS and isinstance(v,dict)}
    if "codex_in_team" in body:
        s["codex_in_team"] = bool(body["codex_in_team"])
    if "parallel" in body:	# API tasks at once; queue.sh reads it while it runs
        s["parallel"] = "max" if str(body["parallel"]) == "max" else max(1, min(16, int(body["parallel"] or 3)))
    if "team" in body and isinstance(body["team"], dict):	# models per API task, by class (team.py)
        s["team"] = {k: max(0, min(6, int(body["team"].get(k) or 0))) for k in ("frontier", "large", "small")}
        if not sum(s["team"].values()):
            s["team"] = {"frontier": 1, "large": 2, "small": 1}
    if "model_tiers" in body and isinstance(body["model_tiers"], dict):
        s["model_tiers"] = {re.sub(r"[^\w:./+-]", "", str(m))[:120]: t for m, t in body["model_tiers"].items()
                            if t in ("frontier", "large", "small")}
    if "fallback" in body:	# subscription CLIs to try, in order, when one hits its usage limit
        fb = body["fallback"] if isinstance(body["fallback"], list) else str(body["fallback"]).split(",")
        s["fallback"] = [x for x in (re.sub(r"[^\w:.-]", "", str(v).strip()) for v in fb) if x.startswith("cli:")][:6]
    if "api_fallback" in body and isinstance(body["api_fallback"], dict):
        # API -> CLI handoff when a task collects too many cooldown waits
        # (agent.py reads the same key from settings.json)
        v = body["api_fallback"]
        order = [x for x in (re.sub(r"[^\w:.-]", "", str(o).strip()) for o in (v.get("order") or []))
                 if x.startswith("cli:") and x[4:] in CLIS]
        try:
            cd = max(1, min(120, int(v.get("cooldowns") or 8)))
        except (TypeError, ValueError):
            cd = 8
        s["api_fallback"] = {"enabled": bool(v.get("enabled")), "cooldowns": cd,
                             "order": list(dict.fromkeys(order))[:6] or ["cli:vibe", "cli:codex", "cli:claude"]}
    if "cli_fallback_workdir" in body:
        # default workdir given to tasks without one when the runner hands them
        # to a CLI (cli-run.sh only runs repo tasks); empty = don't assign
        s["cli_fallback_workdir"] = str(body["cli_fallback_workdir"])[:300].strip()
    if "refresh_s" in body:
        s["refresh_s"] = max(1, min(60, int(body["refresh_s"] or 3)))
    for c, cv in (body.get("cli") or {}).items():
        if c in s["cli"] and isinstance(cv, dict):
            if "enabled" in cv:
                s["cli"][c]["enabled"] = bool(cv["enabled"])
            if cv.get("cmd"):
                s["cli"][c]["cmd"] = re.sub(r"[^\w./+-]", "", str(cv["cmd"]))[:200]
    write_json(SETTINGS, s)
    PROJECTS_CACHE.update(at=0, projects=None)
    _cli_cache["t"] = 0
    API_STATUS_CACHE["at"] = 0
    key = str(body.get("api_key") or "").strip()
    if key and kr:
        try: kr.set_key(KEY_NAME, key)
        except OSError: pass
    return s


def project_list():
    if PROJECTS_CACHE["projects"] is not None and time.time()-PROJECTS_CACHE["at"] < 30:
        return PROJECTS_CACHE["projects"]
    s = settings(); pins=s.get("pinned_projects", PINNED_PROJECTS)
    roots = s.get("project_roots") or ([workdir()] if os.path.isdir(workdir()) else [])
    excludes = set(s.get("project_excludes", [".git", "node_modules", ".venv", "venv", "vendor", "build", "dist"]))
    depth = int(s.get("project_depth", 5)); found = {}
    for root in roots:
        root = os.path.realpath(os.path.expanduser(root))
        if not os.path.isdir(root): continue
        for base, dirs, files in os.walk(root):
            rel = os.path.relpath(base, root); lev = 0 if rel == "." else rel.count(os.sep)+1
            dirs[:] = sorted(d for d in dirs if d not in excludes and not d.startswith("."))
            if ".git" in dirs or os.path.exists(os.path.join(base, ".git")):
                canon = os.path.realpath(base)
                if canon not in found:
                    gi = git_info(canon)
                    pin=next((x for x in pins if os.path.realpath(os.path.expanduser(x.get("path", "")))==canon),None)
                    public=canon.endswith("/publish/oneplus2-mainline")
                    found[canon] = {"id": canon, "name": "copia pubblica" if public else pin.get("name",os.path.basename(canon)) if pin else os.path.basename(canon), "path": canon, "pinned":bool(pin), "public_copy":public, "git": gi}
                dirs[:] = []
            elif lev >= depth: dirs[:] = []
    for pin in pins:
        canon=os.path.realpath(os.path.expanduser(pin.get("path", "")))
        if canon and os.path.isdir(canon) and os.path.exists(os.path.join(canon,".git")) and canon not in found:
            found[canon]={"id":canon,"name":pin.get("name") or os.path.basename(canon),"path":canon,"pinned":True,"public_copy":False,"git":git_info(canon)}
    public=os.path.realpath(os.path.expanduser("~/publish/oneplus2-mainline"))
    if os.path.isdir(public) and os.path.exists(os.path.join(public,".git")) and public not in found:
        found[public]={"id":public,"name":"copia pubblica","path":public,"pinned":False,"public_copy":True,"git":git_info(public)}
    mapping = read_json(TASK_PROJECTS, {})
    proposal_path=os.path.join(G,"task-projects-proposed.json")
    if not os.path.exists(proposal_path):
        proposal={}
        for num,name,path in task_files():
            text=read(path,12000).lower(); title=title_of(text,name).lower()
            rules={"agent-dashboard":r"dashboard|coda|agent|claude|router|modello|freellm|ssh",
                   "ztOS":r"ztos|ztmetro|interfaccia|menu|spegnimento|diagnostica",
                   "oneplus2-mainline":r"kernel|telefono|porting|gpu|wifi|wi-fi|audio|adsp|usb|batter|sensor|tsens|bluetooth|\bbt\b"}
            title_hits=[project for project,pattern in rules.items() if re.search(pattern,title)]
            if len(title_hits)==1: proposal[str(num)]=title_hits[0]
            elif not title_hits:
                scores={project:len(re.findall(pattern,text)) for project,pattern in rules.items()}
                best=max(scores,key=scores.get)
                if scores[best] and list(scores.values()).count(scores[best])==1: proposal[str(num)]=best
        write_json(proposal_path,proposal)
    for p in found.values():
        aliases={p["id"],p["name"],os.path.basename(p["path"])}
        pin=next((x for x in pins if os.path.realpath(os.path.expanduser(x.get("path","")))==p["path"]),None)
        if pin: aliases.add(pin["name"])
        p["tasks"] = [j for j in all_jobs() if mapping.get(str(j["num"])) in aliases]
        try: p["last_commit"]=(git_info(p["path"]).get("log") or [{}])[0].get("subject", "")
        except Exception: p["last_commit"]=""
    projects=sorted(found.values(),key=lambda p:(not p["pinned"],p["name"].lower(),p["path"]))
    PROJECTS_CACHE.update(at=time.time(),projects=projects)
    return projects


def project_home(path):
    p = os.path.realpath(path)
    roots=settings().get("project_roots", [workdir()]); roots += [x.get("path","") for x in settings().get("pinned_projects",PINNED_PROJECTS)]
    roots += ["~/publish/oneplus2-mainline"]
    if not any(p == os.path.realpath(os.path.expanduser(r)) or p.startswith(os.path.realpath(os.path.expanduser(r))+os.sep) for r in roots if r):
        return None
    gi = git_info(p); readmes=[]; total=0
    for base,dirs,files in os.walk(p):
        rel=os.path.relpath(base,p); depth=0 if rel=="." else rel.count(os.sep)+1
        dirs[:]=sorted(d for d in dirs if not d.startswith(".") and d not in {"node_modules","vendor","build","dist","target"}) if depth<2 else []
        for name in sorted(files):
            if not name.lower().endswith((".md",".rst")) or name.startswith("."): continue
            fp=os.path.join(base,name)
            try: size=os.path.getsize(fp)
            except OSError: continue
            if size>100000 or total+size>120000: continue
            content=read(fp,18000); readmes.append({"name":os.path.relpath(fp,p),"text":content});total+=len(content)
        if total>=120000: break
    readmes.sort(key=lambda x:(0 if x["name"].lower().startswith("readme") else 1,x["name"].lower()))
    return {"git":gi, "readmes":readmes}


def linked_sessions(project):
    """Claude sessions linked to a project in settings project_sessions (one id or a list);
    a linked session shows up there even if it was started in another folder."""
    v = settings().get("project_sessions", {}).get(os.path.realpath(project), [])
    return [v] if isinstance(v, str) and v else [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def session_cwd(sid):
    """Folder a Claude session was started in (claude --resume only finds it from there)."""
    root = os.environ.get("AGENT_CLAUDE_PROJECTS", os.path.expanduser("~/.claude/projects"))
    for base, _, files in os.walk(root):
        if sid + ".jsonl" in files:
            ev = claude_events(os.path.join(base, sid + ".jsonl"))
            return next((x.get("cwd") for x in ev if x.get("cwd")), "")
    return ""


SESSION_META = {}	# transcript path -> (mtime, size, {"cwd", "title"} or None)


def claude_sessions(project):
    root=os.environ.get("AGENT_CLAUDE_PROJECTS", os.path.expanduser("~/.claude/projects"))
    canon=os.path.realpath(project); out=[]; seen=set(); linked=set(linked_sessions(project))
    if not os.path.isdir(root): return out
    for base, _, files in os.walk(root):
        for fn in files:
            if not fn.endswith(".jsonl"): continue
            sid=os.path.basename(fn)[:-6]
            if sid in seen: continue
            path=os.path.join(base,fn)
            try: st=os.stat(path)
            except OSError: continue
            hit=SESSION_META.get(path)
            if hit and hit[0]==st.st_mtime and hit[1]==st.st_size: meta=hit[2]
            else:
                events=claude_events(path, include_side=False); meta=None
                if events:
                    cwd0=next((e.get("cwd") for e in events if e.get("cwd")), "")
                    ue=[e for e in events if e.get("role")=="user" and e.get("text","").strip() and not e.get("text","").lstrip().startswith("Below is a conversation log from a Claude Code coding session")]
                    if ue: meta={"cwd":cwd0,"title":next((e.get("title") for e in events if e.get("title")), "") or ue[0].get("text","").strip().splitlines()[0][:90]}
                SESSION_META[path]=(st.st_mtime,st.st_size,meta)
            if not meta: continue
            cwd=meta["cwd"]
            if os.path.realpath(cwd or "/") != canon and sid not in linked: continue
            title=meta["title"]
            out.append({"id":sid,"title":title,"cwd":os.path.basename(os.path.realpath(cwd or "/")),"mtime":os.path.getmtime(path),"linked":sid in linked})
            seen.add(sid)
    return sorted(out,key=lambda x:(not x["linked"],-x["mtime"]))[:100]


def freellm_usage():
    endpoint=settings().get("freellm_endpoint","").strip().rstrip("/")
    if not endpoint: return {"source":"FreeLLMAPI non configurato","updated":None,"usage":"n/d","benchmark":"n/d"}
    from urllib.parse import urlsplit
    parts=urlsplit(endpoint)
    if parts.scheme not in ("http","https") or not parts.hostname or parts.username or parts.password: return {"source":"endpoint non valido","updated":None,"usage":"n/d","benchmark":"n/d"}
    try:
        api_base=endpoint if endpoint.endswith("/v1") else endpoint+"/v1"
        origin=api_base[:-3]
        headers={}; key=kr.get_key(KEY_NAME) if kr else None
        if key: headers["Authorization"]="Bearer "+key
        req=urllib.request.Request(api_base+"/usage",headers=headers)
        with urllib.request.urlopen(req,timeout=5) as response: data=json.loads(response.read(1_000_000))
        usage={k:v for k,v in data.items() if isinstance(v,(int,float,str)) and any(x in k.lower() for x in ("token","request","limit","remaining","reset"))} if isinstance(data,dict) else {}
        benchmark="n/d"; bench_source="n/d"
        for route in ("/api/benchmarks","/api/models/benchmarks","/api/routing/score","/v1/models?available=true","/api/free-tier"):
            try:
                target=(api_base+route[3:]) if route.startswith("/v1/") else (origin+route)
                req=urllib.request.Request(target,headers=headers)
                with urllib.request.urlopen(req,timeout=4) as response: bdata=json.loads(response.read(1_000_000))
                vals=bdata.get("data",bdata.get("models",bdata)) if isinstance(bdata,dict) else bdata
                if isinstance(vals,list) and any(isinstance(x,dict) and any(k in x for k in ("score","benchmark","intelligence_score","intelligence_rank")) for x in vals):
                    def rank(row):
                        for k in ("score","benchmark","intelligence_score"):
                            if isinstance(row.get(k),(float,int)): return -row[k]
                        v=row.get("intelligence_rank"); return float(v) if isinstance(v,(float,int)) else 1e12
                    benchmark=sorted(vals,key=rank); bench_source=route; break
            except Exception: pass
        return {"source":api_base+"/usage","updated":time.time(),"usage":usage or "n/d","benchmark":benchmark,"benchmark_source":bench_source}
    except Exception: return {"source":parts.scheme+"://"+parts.netloc+parts.path+("/usage" if parts.path.endswith("/v1") else "/v1/usage"),"updated":None,"usage":"n/d","benchmark":"n/d"}


def claude_events(path, include_side=False):
    events=[]
    def redact(s):
        s=str(s)
        s=re.sub(r"(?i)(api[_-]?key|token|password|secret)(\s*[:=]\s*)([^\s,;]+)",r"\1\2[redatto]",s)
        s=re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b","[chiave redatta]",s)
        s=re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----","[chiave privata redatta]",s,flags=re.S)
        return s
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try: e=json.loads(line)
                except ValueError: continue
                if e.get("isSidechain") and not include_side: continue
                typ=e.get("type")
                if typ not in ("user","assistant","custom-title"): continue
                if typ=="custom-title": events.append({"type":typ,"title":e.get("customTitle","")}); continue
                msg=e.get("message") or {}; content=msg.get("content",""); blocks=[]
                if isinstance(content,str): blocks=[{"type":"text","text":content}]
                elif isinstance(content,list): blocks=content
                for b in blocks:
                    if not isinstance(b,dict) or b.get("type")=="tool_result": continue
                    if b.get("type")=="text": events.append({"type":"message","role":typ,"text":redact(b.get("text",""))[:30000],"time":e.get("timestamp"),"model":msg.get("model"),"cwd":e.get("cwd")})
                    elif b.get("type")=="thinking": events.append({"type":"thinking","role":"assistant","text":redact(b.get("thinking",b.get("text","")))[:30000],"time":e.get("timestamp"),"cwd":e.get("cwd")})
                    elif b.get("type")=="tool_use": events.append({"type":"tool","role":"assistant","name":b.get("name","tool"),"text":redact(json.dumps(b.get("input",{}),ensure_ascii=False))[:4000],"time":e.get("timestamp"),"cwd":e.get("cwd")})
    except OSError: pass
    return events[-500:]


def run_claude(run_id, cwd, session, prompt, timeout):
    lock=CHAT_LOCKS.setdefault(session, threading.Lock())
    state=CHAT_RUNS[run_id]
    if not lock.acquire(False): state.update(status="error", error="sessione già in uso"); return
    try:
        exe=shutil.which(settings().get("cli",{}).get("claude",{}).get("cmd") or "claude") or "claude"
        cmd=[exe,"--model",settings().get("claude_model") or "claude-opus-5-5","-p","--resume",session,"--fork-session",
             "--output-format","stream-json","--verbose","--allowedTools","Read,Glob,Grep"]
        env={k:v for k,v in os.environ.items() if k!="ANTHROPIC_MODEL"}	# "auto" there breaks the CLI
        if prompt.startswith("/compact"):
            cmd.append(prompt); prompt=""
        proc=subprocess.Popen(cmd,cwd=cwd,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
        RUN_PROCS[run_id]=proc
        state.update(status="running",pid=proc.pid)
        try:
            proc.stdin.write(prompt); proc.stdin.close()
            deadline=time.time()+timeout
            while proc.poll() is None:
                if state.get("stop") or time.time()>deadline:
                    proc.terminate(); state["status"]="stopped" if state.get("stop") else "timeout"; break
                ready,_,_=select.select([proc.stdout],[],[],0.25)
                if not ready: continue
                line=proc.stdout.readline()
                if not line: continue
                if len(state["output"])<100000:
                    try:
                        obj=json.loads(line); typ=obj.get("type")
                        if obj.get("session_id") and obj.get("session_id") != session: state["child_session"]=obj["session_id"]
                        if typ in ("assistant","result"):
                            msg=obj.get("message",{}); cont=msg.get("content",[])
                            if isinstance(obj.get("result"),str): state["output"] += obj["result"]
                            elif isinstance(cont,list): state["output"] += "".join(x.get("text","") for x in cont if isinstance(x,dict) and x.get("type")=="text")
                    except ValueError: pass
            if proc.poll() is None: proc.wait(timeout=5)
            if state["status"]=="running": state.update(status="done" if proc.returncode==0 else "error", exit=proc.returncode)
            if state.get("status")=="done" and state.get("child_session"):
                cfg=settings(); sessions=cfg.get("project_sessions",{})
                for k,v in list(sessions.items()):
                    ids=[v] if isinstance(v,str) else list(v)
                    if session in ids: sessions[k]=[state["child_session"] if x==session else x for x in ids]
                cfg["project_sessions"]=sessions; write_json(SETTINGS,cfg); state["session"]=state["child_session"]
        except Exception as ex:
            proc.kill(); state.update(status="error",error=str(ex)[:300])
    finally: lock.release()
    RUN_PROCS.pop(run_id,None)


def master_file(project):
    os.makedirs(os.path.join(G,"project-chats"),exist_ok=True)
    import hashlib
    return os.path.join(G,"project-chats",hashlib.sha256(os.path.realpath(project).encode()).hexdigest()+".json")


def run_master(rid, project, executor, prompt, effort=""):
    state=CHAT_MASTER[rid]; state.update(status="running")
    rules=read(os.path.join(HERE,"MASTER-MISTRAL.md"),40000)
    automatic=executor=="auto"
    lock=CHAT_LOCKS.setdefault("master:"+os.path.realpath(project),threading.Lock())
    if not lock.acquire(False): state.update(status="error",error="chat master del progetto già in uso"); return
    try:
        history=read_json(master_file(project),[])
        context="\n\n".join(("Giudice: " if m.get("role")=="assistant" else "Utente: ")+str(m.get("text","")) for m in history[-24:])
        full_prompt=((rules+"\n\n") if rules else "")+((context+"\n\nUtente: "+prompt) if context else prompt)
        if executor=="auto":
            inventory={x["id"]:x for x in model_inventory()}
            order=[x for x in settings().get("model_priority",[]) if x in inventory]
            order += [x["id"] for x in model_inventory() if x["id"] not in order]
            executor=next((x for x in order if inventory.get(x,{}).get("state")=="disponibile" and (not x.startswith("cli:") or settings().get("judge_cli_enabled"))),"")
            if not executor: raise RuntimeError("nessun modello utilizzabile; controlla stato e motivo")
        if executor.startswith("cli:"):
            name=executor[4:]; meta=cli_status().get(name)
            if name not in CLIS or not meta or not meta.get("enabled") or not meta.get("path"):
                # Auto fallback follows single-model priority, then available API.
                if executor!="auto": raise RuntimeError("esecutore CLI non disponibile")
                executor=next(("cli:"+n for n,x in cli_status().items() if x.get("enabled") and x.get("path")),"")
            if executor.startswith("cli:"):
                name=executor[4:]; exe=cli_status()[name]["path"]
                cmds={"claude":[exe,"-p","--output-format","stream-json"],"codex":[exe,"exec","--json","-"],"gemini":[exe,"-p","-"]}
                if name=="claude":
                    session_path=master_file(project)+".session"
                    session=read(session_path).strip()
                    if session:
                        argv=[exe,"-p","--resume",session,"--output-format","stream-json"]
                    else:
                        session=str(uuid.uuid4()); argv=[exe,"-p","--session-id",session,"--output-format","stream-json"]
                        with open(session_path,"w") as f: f.write(session)
                    if effort: argv[1:1]=["--effort",effort]
                if name!="claude":
                    argv=cmds[name]
                    if name=="codex" and effort: argv[2:2]=["-c","model_reasoning_effort="+effort]
                p=subprocess.run(argv,input=full_prompt,cwd=project,capture_output=True,text=True,timeout=300)
                if p.returncode: raise RuntimeError((p.stderr or p.stdout)[-2000:])
                answer=p.stdout[-30000:]
                if name=="claude":
                    pieces=[]
                    for line in p.stdout.splitlines():
                        try:
                            obj=json.loads(line)
                            if isinstance(obj.get("result"),str): pieces.append(obj["result"])
                            for c in (obj.get("message") or {}).get("content",[]):
                                if isinstance(c,dict) and c.get("type")=="text": pieces.append(c.get("text",""))
                        except ValueError: continue
                    answer="\n".join(pieces) or answer
            else: raise RuntimeError("nessun esecutore CLI disponibile")
        else:
            models=api_models(); model=executor.removeprefix("api:")
            candidates=[m for m in models if next((x for x in model_inventory() if x["id"]==m),{}).get("state")=="disponibile"] if automatic else [model]
            if model!="auto" and not automatic: candidates=[model]
            if not candidates: raise RuntimeError("nessun modello API utilizzabile; controlla stato e motivo")
            endpoint=os.environ.get("AGENT_API_URL","")
            if not endpoint:
                configured=settings().get("freellm_endpoint","").strip().rstrip("/")
                endpoint=((configured if configured.endswith("/v1") else configured+"/v1")+"/chat/completions") if configured else "http://127.0.0.1:8080/v1/chat/completions"
            key=api_secret()
            msgs=([{"role":"system","content":rules}] if rules else [])+[{"role":m.get("role","user"),"content":m.get("text","")} for m in history[-24:]]+[ {"role":"user","content":prompt} ]
            failure=None
            for candidate in candidates:
                try:
                    payload={"model":candidate,"messages":msgs}
                    if effort and re.search(r"(?:gpt|o1|o3|o4|reasoning)",candidate,re.I): payload["reasoning_effort"]=effort
                    req=urllib.request.Request(endpoint,data=json.dumps(payload).encode(),headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"})
                    with urllib.request.urlopen(req,timeout=180) as resp: data=json.loads(resp.read(2_000_000))
                    answer=data["choices"][0]["message"]["content"]
                    if isinstance(answer,list): answer="\n".join(x.get("text","") for x in answer if isinstance(x,dict))
                    executor=candidate; failure=None; break
                except Exception as ex:
                    failure=ex
                    if not automatic: raise
            if failure: raise RuntimeError("fallback API esauriti: "+str(failure)[:500])
        state.update(status="done",answer=str(answer)[:30000],executor=executor)
    except Exception as e: state.update(status="error",error=str(e)[:1500])
    path=master_file(project); history=read_json(path,[])
    history.extend([{"role":"user","text":prompt,"time":time.time()},{"role":"assistant","text":state.get("answer",state.get("error","")),"time":time.time(),"executor":state.get("executor",executor)}])
    write_json(path,history[-200:])
    lock.release()


PAGE = r"""<!doctype html>
<html lang="it"><head><meta charset="utf-8">
<link rel="icon" href="data:,">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Agent Dashboard</title>
<style>
:root{--bg:#09090b;--surface:#111113;--surface-2:#18181b;--border:#27272a;--text:#fafafa;--muted:#a1a1aa;--accent:#6366f1;--accent-hover:#818cf8;--ok:#22c55e;--warn:#f59e0b;--bad:#ef4444;--r-sm:6px;--r:10px;--r-lg:14px;--shadow:0 1px 2px rgb(0 0 0/.25);--shadow-raised:0 8px 24px rgb(0 0 0/.18)}
[data-theme=light]{--bg:#fafafa;--surface:#fff;--surface-2:#f4f4f5;--border:#e4e4e7;--text:#09090b;--muted:#71717a}

*{box-sizing:border-box}html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
display:grid;grid-template-columns:var(--listw,300px) 1fr var(--sidew,380px);grid-template-rows:100%;overflow:hidden}
aside,main,section{min-height:0;display:flex;flex-direction:column}
aside{background:var(--surface);border-right:1px solid var(--border)}
.brand{padding:14px 14px 6px;font-weight:600;font-size:15px;display:flex;align-items:flex-start;gap:8px}
.brand .bt{flex:1;min-width:0}
.brand small{display:block;color:var(--muted);font-weight:400;font-size:12px;margin-top:2px}
.proj{margin:0 12px 6px;font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.search{margin:0 12px 8px;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);font:inherit}
.filters{display:flex;gap:4px;padding:0 12px 8px;overflow-x:auto}
.filters button{background:none;border:1px solid var(--border);color:var(--muted);border-radius:12px;padding:2px 9px;cursor:pointer;font-size:12px;white-space:nowrap}
.filters button.on{color:var(--text);border-color:var(--accent)}
#list{overflow-y:auto;flex:1;padding:0 6px 10px}
.item{padding:8px 10px;border-radius:8px;cursor:pointer;display:flex;gap:8px;align-items:flex-start}
.item:hover{background:var(--surface-2)}.item.sel{background:var(--surface-2)}
.dot{width:8px;height:8px;border-radius:50%;margin-top:6px;flex:none;background:var(--muted)}
.dot.in-corso{background:var(--warn);animation:p 1.2s infinite}.dot.fatto{background:var(--ok)}
.dot.fermo{background:var(--bad)}.dot.in-coda{background:var(--muted)}
.dot.review{background:var(--ok)}.dot.review.pending{background:var(--warn);animation:p 1.2s infinite}.dot.review.rejected{background:var(--bad)}
@keyframes p{50%{opacity:.3}}
.item .t{font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .m{font-size:11px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;align-items:center;gap:6px;margin-top:2px}
.item .m>*{flex:none;display:inline-flex;align-items:center;vertical-align:middle}
.item .m .mico{width:13px;height:13px}
.item .m .mi{width:16px;height:16px;font-size:9px}
.item .m .dot{vertical-align:middle}
.item .badge,.item .chip{border:none;background:transparent;padding:0 4px}
.prioic{display:inline-flex;align-items:center}
.prioic .mico{width:13px;height:13px}
.item .tw{min-width:0;flex:1}
main{border-right:1px solid var(--border)}
.head{padding:10px 18px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;gap:8px}
.head h2{margin:0;font-size:16px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.head .meta{color:var(--muted);font-size:12px;margin-top:6px;display:flex;flex-wrap:wrap;gap:6px;align-items:center}

body.pick .head{display:none}
.topbar-stats{color:var(--muted);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:0 1 auto}
.mico{width:13px;height:13px;flex:none;color:var(--muted)}
.brand{display:none}
.composer .metachips{border-bottom:1px solid var(--border);padding-bottom:.4rem;margin-bottom:.4rem}
.metachips select{max-width:150px;min-height:26px;padding:0 4px;font-size:.75rem}
.head select{background:var(--surface-2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:3px 6px;font-size:12px;max-width:180px}
.back{display:none;margin-bottom:8px}
.menu{display:none}
.badge{display:inline-block;padding:1px 7px;border-radius:9px;font-size:11px;border:1px solid var(--border)}
.badge.ok{color:var(--ok);border-color:var(--ok)}.badge.bad{color:var(--bad);border-color:var(--bad)}
.badge.warn{color:var(--warn);border-color:var(--warn)}
#conv{flex:1;overflow-y:auto;padding:18px}
.msg{max-width:860px;margin:0 auto 14px}
.who{font-size:12px;color:var(--muted);margin-bottom:4px;display:flex;align-items:center;gap:6px}
.who.err{color:var(--bad)}.who.warn{color:var(--warn)}.who.run{animation:p 1.2s infinite}
.who.toolrow{max-width:860px;margin:0 auto 2px;cursor:pointer;padding-left:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex}
.who.toolrow .tt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.who.toolrow .ttok{flex:none;opacity:.8}
.who.logrow{max-width:860px;margin:0 auto 2px;padding-left:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;cursor:pointer}
.who.logrow .tt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.who.logrow .ttok{flex:none;opacity:.8;margin-left:auto;padding-left:10px}
.who.logrow.open{white-space:normal;align-items:flex-start}
.who.logrow.open .tt{white-space:normal;overflow:visible}
.who.logrow .mico{flex:none}
.bubble{background:var(--surface-2);border-radius:12px;padding:10px 14px;word-wrap:break-word;overflow-x:auto}
.bubble.task{background:var(--surface-2)}
.bubble.review{border:1px solid var(--accent)}
.bubble.err{border:1px solid var(--bad);background:var(--bad)1a}
.bubble.warn{border:1px solid var(--warn);background:var(--warn)1a}
.bubble.run{animation:p 1.2s infinite}
.bubble.think{color:var(--muted)}
.msg details pre{margin:6px 0;padding:8px 10px;background:var(--surface-2);border:1px solid var(--border);border-radius:8px;max-height:300px;overflow:auto;white-space:pre-wrap;font-size:12px}
.act.err pre{border-color:var(--bad);color:var(--bad)}
.act{max-width:860px;margin:0 auto 6px;font-size:13px;color:var(--muted);padding-left:30px;overflow-wrap:anywhere}
.act details summary{cursor:pointer;list-style:none}.act details summary::-webkit-details-marker{display:none}
.act details summary:hover{color:var(--text)}
.act pre{margin:6px 0;padding:8px 10px;background:var(--surface-2);border:1px solid var(--border);border-radius:8px;max-height:300px;overflow:auto;white-space:pre-wrap;color:var(--text);font-size:12px}
.note{max-width:860px;margin:0 auto 12px;font-size:12px;color:var(--warn);padding:4px 10px}
.note.err{color:var(--bad)}
.note.info{color:var(--muted)}
.composer{border-top:1px solid var(--border);padding:12px 18px}
.composer form{max-width:860px;margin:0 auto;display:flex;gap:8px}
textarea{flex:1;resize:none;height:62px;border-radius:12px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);padding:10px;font:inherit;min-width:0}
.hint{max-width:860px;margin:5px auto 0;font-size:11px;color:var(--muted)}
section{background:var(--surface);position:relative}
body.sidecol{grid-template-columns:var(--listw,300px) 1fr 0}
body.sidecol section{display:none}
.sort{width:calc(100% - 24px);margin:0 12px 8px;background:var(--surface-2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:6px;font:inherit;font-size:12px}
.tabs{display:flex;border-bottom:1px solid var(--border)}
.tabs button{flex:1;background:none;border:0;color:var(--muted);padding:11px 4px;cursor:pointer;font-size:13px;border-bottom:2px solid transparent}
.tabs button.on{color:var(--text);border-bottom-color:var(--accent)}
#side{flex:1;overflow-y:auto;padding:14px 16px;font-size:14px}
.drawer-head{display:none}
.logtools{position:sticky;top:-14px;background:var(--surface);z-index:1;padding:4px 0 9px;display:flex;gap:6px;flex-wrap:wrap}
.logtools input,.logtools select{min-width:0;flex:1;background:var(--surface-2);color:var(--text);border:1px solid var(--border);border-radius:7px;padding:7px;font:inherit}
.logtools button{background:none;color:var(--text);border:1px solid var(--border);border-radius:7px;padding:6px 9px;cursor:pointer}
#logview{height:100%;min-height:50vh;overflow:auto;position:relative;background:var(--surface-2);border-radius:8px;font:12px/20px ui-monospace,SFMono-Regular,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.logspacer{width:1px;opacity:0}.logrows{position:absolute;left:0;right:0;top:0}.logrow{padding:0 7px;border-bottom:1px solid var(--border);overflow:hidden}.logrow.error{background:var(--bad)33;color:var(--bad)}.logrow.warn{background:var(--warn)33;color:var(--warn)}.logrow.info{color:var(--muted)}

.md{font-size:14px;line-height:1.6;overflow-wrap:anywhere}
.md h1,.md h2,.md h3,.md h4{margin:14px 0 6px;line-height:1.3}.md h1{font-size:18px}.md h2{font-size:16px}.md h3,.md h4{font-size:14px}
.md p{margin:6px 0}.md ul,.md ol{margin:6px 0;padding-left:22px}.md li{margin:2px 0}
.md code{background:var(--surface-2);border:1px solid var(--border);border-radius:5px;padding:0 4px;font-size:12.5px}
.md pre{background:var(--surface-2);border:1px solid var(--border);border-radius:8px;padding:10px;overflow:auto;font-size:12.5px;line-height:1.45}
.md pre code{border:0;padding:0;background:none}
.md table{border-collapse:collapse;margin:8px 0;font-size:13px;display:block;overflow-x:auto}
.md th,.md td{border:1px solid var(--border);padding:5px 8px;text-align:left;vertical-align:top}
.md th{background:var(--surface-2)}.md blockquote{margin:6px 0;padding:2px 10px;border-left:3px solid var(--accent);color:var(--muted)}
.md hr{border:0;border-top:1px solid var(--border);margin:12px 0}.md a{color:var(--accent)}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.stat{background:var(--surface-2);border:1px solid var(--border);border-radius:8px;padding:7px 9px}
.stat b{display:block;font-size:16px}.stat span{font-size:11px;color:var(--muted)}
h4{margin:14px 0 6px;font-size:13px}
.empty{color:var(--muted);text-align:center;margin-top:30vh}
.mi{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:50%;color:#fff;font-size:11px;font-weight:700;flex:none}.mi.run{animation:p 1.2s infinite}
.mi.s{width:16px;height:16px;font-size:9px}
.quota-box{display:grid;gap:8px;margin:6px 0 12px}.qrow{display:flex;gap:9px;align-items:flex-start;padding:9px 10px;border:1px solid var(--border);border-radius:11px;background:var(--surface-2)}
.qmain{flex:1;min-width:0}.qname{font-weight:600;font-size:13px;display:flex;gap:6px;align-items:baseline;flex-wrap:wrap}.qname small,.qpace{color:var(--muted);font-weight:400;font-size:11px}
.qwin{display:grid;grid-template-columns:72px 1fr 38px;gap:8px;align-items:center;font-size:12px;margin-top:5px}.qbar{height:7px;border-radius:9px;background:var(--border);overflow:hidden}
.qbar i{display:block;height:100%;border-radius:9px;transition:width .6s ease}.qwin b{text-align:right;font-variant-numeric:tabular-nums}.mi svg{width:62%;height:62%;display:block}
#chat{display:flex;flex-direction:column;flex:1;min-height:0}
#ana{flex:1;overflow-y:auto;padding:18px 22px;display:none}
body.ana #ana{display:block}body.ana #chat{display:none}body.ana section{display:none}body.ana{grid-template-columns:300px 1fr}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;margin-bottom:16px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:10px 12px}
.card b{display:flex;align-items:center;gap:6px;font-size:20px;overflow:hidden;white-space:nowrap}.card span{font-size:12px;color:var(--muted)}
.rank{width:100%;border-collapse:collapse;font-size:13px;margin-bottom:8px}
.rank th{text-align:left;color:var(--muted);font-weight:500;border-bottom:1px solid var(--border);padding:6px;white-space:nowrap}
.rank th[data-s]{cursor:pointer}.rank th.on{color:var(--text)}
.rank td{border-bottom:1px solid var(--border);padding:6px;vertical-align:middle}
.bar{height:8px;border-radius:4px;background:var(--accent);min-width:2px}
.barw{background:var(--surface-2);border-radius:4px;width:100%;min-width:60px;margin-top:3px}
.chart{display:flex;align-items:flex-end;gap:6px;height:140px;border-bottom:1px solid var(--border);padding-top:16px;margin-bottom:4px}
.chart div{flex:1;background:var(--accent);border-radius:4px 4px 0 0;min-height:2px;position:relative}
.chart div span{position:absolute;top:-16px;left:50%;transform:translateX(-50%);font-size:10px;color:var(--muted);white-space:nowrap}
.xl{display:flex;gap:6px;font-size:10px;color:var(--muted)}.xl span{flex:1;text-align:center;overflow:hidden}
.git ul{padding-left:18px}.git li{margin:3px 0}.git code{font-size:12px}
dialog{background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:14px;width:min(680px,94vw);padding:18px;max-height:90vh}
dialog::backdrop{background:#0009}
dialog input,dialog textarea,dialog select{width:100%;margin:4px 0 10px;border-radius:8px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);padding:9px;font:inherit}
dialog textarea{height:200px;resize:vertical}
dialog label{font-size:13px;color:var(--muted)}
.two{display:grid;grid-template-columns:1fr 1fr;gap:0 10px}
.clirow{display:flex;align-items:center;gap:10px;border:1px solid var(--border);border-radius:10px;padding:8px 10px;margin-bottom:6px;flex-wrap:wrap}
.clirow input[type=checkbox]{width:auto;margin:0 4px 0 0}.clirow input[type=text]{margin:0;width:130px}
.clirow .ci{flex:1;min-width:140px;font-size:13px}.clirow .ci small{display:block;color:var(--muted);overflow-wrap:anywhere}
.row{display:flex;gap:8px;justify-content:flex-end}

#projects{display:none;position:fixed;inset:0;z-index:10;background:var(--bg);overflow:auto;padding:76px 24px 24px}body.projects #projects{display:block;animation:page-in .18s ease both}body.projects>aside,body.projects>main,body.projects>section{display:none!important}.project-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:14px}.project-card{border:1px solid var(--border);border-radius:14px;padding:17px;background:var(--surface);cursor:pointer;animation:arrive .22s ease both}.project-card:hover{border-color:var(--accent);transform:translateY(-2px)}dialog[open]{animation:page-in .16s ease both}body.pick #chat{animation:page-in .16s ease both}@keyframes page-in{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}@keyframes arrive{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:none}}@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation-duration:.01ms!important;transition-duration:.01ms!important;scroll-behavior:auto!important}}
.home-head{display:flex;justify-content:space-between;align-items:center;gap:14px;margin-bottom:22px}.home-head h1{margin:0;font-size:clamp(25px,4vw,36px)}.home-head p{margin:4px 0;color:var(--muted)}.project-card{cursor:pointer;transition:transform .14s,border-color .14s,box-shadow .14s}.project-card:hover{box-shadow:var(--shadow)}.project-icon{width:42px;height:42px;border-radius:13px;display:grid;place-items:center;background:color-mix(in srgb,var(--project-color,var(--accent)) 18%,var(--surface));color:var(--project-color,var(--accent));font-size:21px}.project-card{border-top:3px solid var(--project-color,var(--accent))}.project-card h2{font-size:18px;margin:12px 0 4px}.project-meta,.project-activity{color:var(--muted);font-size:12px}.project-activity{margin-top:12px;padding-top:10px;border-top:1px solid var(--border);overflow-wrap:anywhere}.proposal{margin:0 0 25px}.proposal-group{border:1px solid var(--border);border-radius:12px;margin:8px 0;background:var(--surface);overflow:hidden}.proposal-group summary{padding:11px 14px;cursor:pointer;font-weight:600}.proposal-row{display:grid;grid-template-columns:60px minmax(150px,1.6fr) minmax(130px,1fr) minmax(180px,1fr) auto;gap:10px;align-items:center;padding:10px 14px;border-top:1px solid var(--border)}.proposal-row select{min-width:0;width:100%;padding:8px;border-radius:8px;background:var(--surface-2);color:var(--text);border:1px solid var(--border);font:inherit}.project-detail{max-width:1280px;margin:0 auto}.project-detail-head{border:1px solid var(--border);border-radius:18px;padding:22px;background:linear-gradient(135deg,var(--surface),var(--bg))}.project-detail-head h1{margin:0 0 5px}.project-columns{display:grid;grid-template-columns:minmax(280px, .9fr) minmax(0,1.3fr);gap:18px;margin-top:18px;align-items:start}.project-pane{min-width:0;border:1px solid var(--border);border-radius:15px;background:var(--surface);padding:16px}
#projects section{display:block;position:static;transform:none;width:auto;height:auto;box-shadow:none}	/* not the task page's side panel rules */.project-pane h2{margin:0 0 12px}.project-task{padding:10px 0;border-top:1px solid var(--border);overflow-wrap:anywhere}.project-task small{color:var(--muted)}.project-readmes{margin-top:18px}.project-readmes pre,.project-pane pre{white-space:pre-wrap;overflow-wrap:anywhere;max-width:100%;overflow:auto;background:var(--surface-2);padding:10px;border-radius:9px}.proposal-controls{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:10px 0}.proposal-controls label{color:var(--muted)}.project-pane input,.project-pane textarea,.project-pane select{max-width:100%;width:100%;margin:4px 0 9px;border-radius:8px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);padding:9px;font:inherit}
.btn-secondary,.btn-primary,.btn-icon,.filters button,.tabs button,.logtools button,.drawer-head button{font-family:inherit;transition:transform .12s,background .12s,border-color .12s,opacity .12s}.btn-secondary{background:var(--surface-2);border:1px solid var(--border);color:var(--text);border-radius:9px;padding:8px 13px;cursor:pointer;font-size:14px}.btn-secondary:hover,.logtools button:hover,.filters button:hover{border-color:var(--accent);transform:translateY(-1px)}button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}.btn-primary:active,.btn:active,.btn-secondary:active{transform:scale(.98)}.btn-primary:disabled,.btn:disabled,.btn-secondary:disabled{opacity:.45;cursor:not-allowed;transform:none}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:var(--surface-2);color:#fff;padding:8px 14px;border-radius:10px;display:none;z-index:9;max-width:90vw}
@media (max-width:1100px){body{grid-template-columns:260px 1fr}section{display:none}body.ana{grid-template-columns:260px 1fr}}
/* phone: one screen at a time — the list, or a task (conversation + tabs), or analytics */
@media (max-width:768px){
 *,*:before,*:after{box-sizing:border-box}
 body,body.ana{display:block;overflow-x:hidden;overflow-y:visible;height:auto;font-size:16px}
 html,body{height:auto;min-height:100%}
 aside{min-height:100vh;border:0}
 main,section{display:none;border:0}
 body.pick aside,body.ana aside{display:none}
 body.pick main{display:flex}body.pick section{display:flex;border-top:1px solid var(--border)}
 body.pick section{position:fixed;z-index:50;right:0;top:0;width:min(92vw,440px);max-width:92vw;height:100vh;height:100dvh;min-width:0;overflow:hidden;box-shadow:none;transform:translateX(102%);transition:transform .2s ease;border:0;pointer-events:none}
 body.drawer section{transform:translateX(0);pointer-events:auto}body.drawer:after{content:"";position:fixed;inset:0;background:#0008;z-index:7}
 .drawer-head{display:flex;align-items:center;justify-content:space-between;padding:8px 12px;border-bottom:1px solid var(--border);font-weight:600}
 .drawer-head button{background:none;color:var(--text);border:0;font-size:22px}
 .menu{display:block}
 body.ana main{display:flex}body.ana section{display:none}
 #conv{flex:none;overflow:visible;padding:14px}#side{overflow:visible}
 .head{position:sticky;top:0;background:var(--bg);z-index:2;padding:10px 14px}
 .back{display:inline-block}.item{padding:12px 10px}.item .t{font-size:15px}.item .m{font-size:13px}
  .filters button{font-size:14px;padding:6px 12px}
 .tabs{position:sticky;top:0;background:var(--surface);z-index:1}.tabs button{padding:14px 4px;font-size:15px}
 #side{overflow:auto;padding:12px;min-height:0;min-width:0;overflow-wrap:anywhere}.logtools{top:-12px}
 #side pre,#side code,#side table{max-width:100%}#side pre{overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}#side table{display:block;overflow-x:auto}#logview{height:calc(100dvh - 100px);min-height:220px;max-width:100%}
 .composer{position:sticky;bottom:0;background:var(--bg);padding:10px 14px calc(10px + env(safe-area-inset-bottom))}
 textarea{font-size:16px;height:52px}
 .act{padding-left:0}.md{font-size:16px}.two{grid-template-columns:1fr}
 #ana{padding:14px}.head select{max-width:none}
}
@media(max-width:700px){#projects{padding:14px}.home-head{align-items:flex-start;flex-direction:column}.home-head>div:last-child{display:flex;gap:7px;flex-wrap:wrap}.project-grid{grid-template-columns:minmax(0,1fr)}.proposal-row{grid-template-columns:46px minmax(0,1fr);gap:6px;padding:10px}.proposal-row .proposed-name{display:none}.proposal-row select,.proposal-row button{grid-column:2}.project-columns{grid-template-columns:minmax(0,1fr);gap:12px}.project-detail-head{padding:16px}.project-detail{min-width:0}.project-readmes{overflow:hidden}.project-pane{padding:13px}.project-card code,.project-detail code{overflow-wrap:anywhere}}
.project-list-mode{display:block}.project-list-mode .project-card{display:grid;grid-template-columns:44px minmax(120px,1fr) minmax(150px,1.2fr) minmax(160px,1.2fr);align-items:center;gap:10px;margin:8px 0;padding:12px 15px}
.project-list-mode .project-card small{grid-column:2/-1;margin-top:-6px;opacity:.75}
#projects a{color:var(--accent);text-decoration:none;font-weight:500}#projects a:hover{text-decoration:underline}	/* links readable on the dark theme */	/* path under the name, not squeezed in the icon column */.project-list-mode .project-card h2,.project-list-mode .project-activity{margin:0;padding:0;border:0}.project-list-mode .project-card small{overflow-wrap:anywhere}.sync-good{color:var(--ok)}.sync-warn{color:var(--warn)}.sync-bad{color:var(--bad)}
@media(max-width:700px){.project-list-mode .project-card{grid-template-columns:38px minmax(0,1fr);gap:5px 9px}.project-list-mode .project-icon{grid-row:span 3}.project-list-mode .project-activity,.project-list-mode .project-card small{grid-column:2}.project-list-mode .project-meta{min-width:0;overflow-wrap:anywhere}}
.project-workspace{--project-cols:30fr 38fr 32fr;display:grid;grid-template-columns:var(--project-cols);gap:12px;margin-top:14px;align-items:stretch;position:relative}.project-workspace>.project-pane{height:min(72vh,900px);overflow:auto}.project-task-list{grid-column:1}.project-task-detail{grid-column:2}.project-doc-pane{grid-column:3}.project-filters{display:grid;gap:6px;margin-bottom:8px}.project-filters>*{min-width:0;width:100%;border:1px solid var(--border);border-radius:8px;padding:7px;background:var(--surface-2);color:var(--text);font:inherit}.project-task-row{display:block;text-align:left;width:100%;border:0;border-top:1px solid var(--border);padding:10px 5px;background:transparent;color:var(--text);cursor:pointer}.project-task-row:hover,.project-task-row.selected{background:var(--surface-2)}.project-task-row small{display:block;color:var(--muted);margin-top:4px}.badge.muted{color:var(--muted);border-color:var(--border)}.project-doc-pane select{max-width:100%;width:100%;padding:8px;background:var(--surface-2);color:var(--text);border:1px solid var(--border);border-radius:8px}.project-doc{max-height:46%;overflow:auto;margin:12px 0;border-bottom:1px solid var(--border)}.project-task-chat{max-height:48%;overflow:auto}.project-task-head h2{font-size:18px}.project-task-body{padding:10px 0}.resize-grip{position:absolute;top:4px;bottom:4px;width:6px;cursor:col-resize;z-index:3;border-radius:6px}.resize-grip:hover{background:var(--accent)}.resize-grip[data-resize="0"]{left:calc(30% - 6px)}.resize-grip[data-resize="1"]{left:calc(68% - 2px)}.project-columns{min-width:0}
.project-workspace>.project-pane{display:block}
.project-sync-chip{display:inline-flex;gap:5px;padding:4px 8px;border:1px solid var(--border);border-radius:999px;background:var(--surface);font-variant-numeric:tabular-nums;font-weight:600}.top-quota{display:flex;gap:6px;flex-wrap:wrap;margin:5px 0}.top-q{position:relative;overflow:hidden;display:inline-flex;align-items:center;gap:4px;border:1px solid var(--border);border-radius:999px;padding:3px 7px;font-size:10px;font-variant-numeric:tabular-nums}.top-q i{position:absolute;left:0;bottom:0;height:2px;background:var(--accent);opacity:.8}
.pane-expand{float:right;min-width:30px;height:30px;border:1px solid var(--border);border-radius:8px;background:var(--surface);color:var(--text);cursor:pointer}
.project-pane.is-collapsed{width:48px!important;min-width:48px!important;max-width:48px!important;padding:6px!important}.project-pane.is-collapsed>:not(h2):not(.pane-expand):not(.pane-close){display:none!important}.project-pane.is-collapsed>h2{font-size:0;gap:0}.project-pane.is-collapsed>h2>:not(.pane-expand):not(.pane-close){display:none!important}.pane-close{float:right;width:30px;height:30px;border:1px solid var(--border);border-radius:var(--r-sm);background:var(--surface-2);color:var(--muted);cursor:pointer}body.pane-fullscreen #projects{z-index:45}.project-pane.is-fullscreen{position:fixed!important;inset:12px!important;z-index:50;width:auto!important;height:auto!important;max-height:none!important;margin:0!important;overflow:auto!important;box-shadow:var(--shadow-raised)}
.skeleton{display:block;height:44px;margin:8px 0;border-radius:9px;background:linear-gradient(90deg,var(--surface-2),var(--surface-2),var(--surface-2));background-size:200% 100%;animation:shimmer 1.4s infinite}@keyframes shimmer{to{background-position:-200% 0}}
@media(max-width:768px){.project-pane.is-collapsed{width:100%!important;max-width:none!important;min-width:0!important}.project-pane.is-fullscreen{inset:0!important;border-radius:0!important}}@media(prefers-reduced-motion:reduce){.skeleton{animation:none}}
@media(max-width:768px){.project-workspace{display:flex;flex-direction:column}.project-workspace>.project-pane{height:auto;max-height:none;overflow:visible}.project-task-list{order:1}.project-task-detail{order:2}.project-doc-pane{order:3}.resize-grip{display:none}.project-doc{max-height:none}.project-task-chat{max-height:none}}

:root{color-scheme:dark;font-family:Inter,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
[data-theme=light]{color-scheme:light}
*{box-sizing:border-box}body{font-size:14px;line-height:1.5}button,input,select,textarea{font:inherit;color:inherit}h1,h2,h3,h4{font-weight:600}code,.stat b,.top-q,.project-sync-chip{font-variant-numeric:tabular-nums}
.btn,.btn-secondary,.btn-primary,.btn-icon,.pane-expand{height:32px;min-height:32px;padding:0 12px;border-radius:var(--r-sm);font-size:13px;display:inline-flex;align-items:center;justify-content:center;gap:6px;transition:background .2s,border-color .2s,color .2s,transform .2s}
.btn,.btn-secondary,.btn-icon,.pane-expand,.logtools button{background:var(--surface-2);border:1px solid rgb(128 128 128/.22);color:var(--text)}
.btn:hover,.btn-secondary:hover,.btn-icon:hover,.pane-expand:hover{background:var(--surface);border-color:var(--accent);transform:none}
.btn:active,.btn-secondary:active,.btn-primary:active,.btn-icon:active{transform:scale(.98)}
.btn.btn-primary,.btn-primary{background:var(--accent);border:1px solid var(--accent);color:white}.btn.btn-primary:hover,.btn-primary:hover{background:var(--accent-hover);border-color:var(--accent-hover);filter:none}
.btn.btn-danger,.btn-danger{color:var(--bad);border-color:var(--bad)}.btn-ghost{background:transparent;border-color:transparent}.btn-icon{width:32px;padding:0;flex:none}
button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.btn:disabled,.btn-secondary:disabled,.btn-primary:disabled{opacity:.45;cursor:not-allowed;transform:none}
.card,.project-pane,.project-card,.project-detail-head,.proposal-group,.qrow,.stat,.clirow{background:var(--surface);border:1px solid var(--border);border-radius:var(--r-lg);padding:16px;box-shadow:none}
.project-card{transition:transform .2s,border-color .2s,box-shadow .2s}.project-card:hover{transform:translateY(-2px);border-color:var(--accent);box-shadow:var(--shadow)}
.badge,.chip,.project-sync-chip{height:22px;min-height:22px;display:inline-flex;align-items:center;gap:4px;padding:0 9px;border:1px solid var(--border);border-radius:999px;background:var(--surface-2);font-size:11px;color:var(--muted)}.badge.ok,.chip.ok{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 40%,var(--border))}.badge.bad,.chip.bad{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 40%,var(--border))}.badge.warn,.badge.warn,.chip.warn{color:var(--warn);border-color:color-mix(in srgb,var(--warn) 40%,var(--border))}
.tabs{position:relative}.tabs button{transition:color .2s,border-color .2s}.tabs button.on{border-bottom-color:var(--accent);color:var(--text)}
input:not([type=checkbox]):not([type=radio]),select,textarea{border-radius:var(--r-sm);border:1px solid var(--border);background:var(--surface-2);color:var(--text)}input:not([type=checkbox]):not([type=radio]),select{min-height:34px;padding:0 10px}textarea{padding:9px 10px}.composer textarea{min-height:62px}.project-filters>*{min-height:34px;padding:0 10px}.project-pane textarea{min-height:80px}
aside>.btn-primary{margin:6px 12px 8px;padding:0 9px;justify-content:flex-start}.card,.project-card,.project-pane,.msg,.act,.note{animation:arrive .18s ease both}.project-grid{gap:12px}.project-card{padding:16px}.project-detail{max-width:none;margin:0 auto}.project-workspace>.project-pane{border-radius:var(--r-lg)}.project-workspace>.project-pane>h2{height:44px;display:flex;align-items:center;justify-content:space-between;margin:0 0 8px;border-bottom:1px solid var(--border);font-size:14px}
#projects{padding:76px 24px 24px;max-width:none}.home-head{max-width:none;margin:0 auto 20px}.home-head h1{font-size:22px}.project-meta,.project-activity{color:var(--muted)}.project-card small{display:block;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.project-card code{white-space:nowrap}.project-detail-head{padding:12px 16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap;border-radius:var(--r)}.project-detail-head h1{font-size:18px;margin:0}.project-detail-head .project-meta{margin-right:auto}.project-detail-head>small{max-width:200px;overflow:hidden;text-overflow:ellipsis}
.chat-title{padding:10px 18px;border-bottom:1px solid var(--border);font-weight:600;font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.topbar{height:52px;position:fixed;z-index:40;inset:0 0 auto;display:flex;align-items:center;gap:12px;padding:0 24px;background:var(--surface);border-bottom:1px solid var(--border)}.topbar-brand{font-weight:600;white-space:nowrap}.topbar-search{position:absolute;left:50%;transform:translateX(-50%);width:min(34vw,420px);margin:0}.topbar-quota{display:flex;gap:6px;margin-left:auto;max-width:28vw;overflow:hidden}.topbar-nav{display:flex;gap:4px}.topbar-nav .btn{background:transparent;border-color:transparent}.topbar-nav .btn:hover{background:var(--surface-2)}body{padding-top:52px}.topbar-search{height:32px}.brand{padding-top:62px}.brand .btn{display:none}
.page-shell{max-width:none;width:100%;margin:0 auto;padding:24px}.head{padding:14px 18px}.head h2{font-size:22px}.head .meta{color:var(--muted)}.card{padding:16px}.stats{gap:8px}.stat{padding:12px}.stat b{font-size:18px}.md h1,.md h2,.md h3{font-weight:600}.progress,.qbar{height:6px;border-radius:999px}.qbar i,.bar{transition:width .6s ease}
#toast{background:var(--surface-2);border:1px solid var(--border);border-radius:var(--r);box-shadow:var(--shadow-raised)}dialog{background:var(--surface);border-color:var(--border);border-radius:var(--r-lg);box-shadow:var(--shadow-raised)}dialog::backdrop{background:rgb(0 0 0/.55)}
@keyframes arrive{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation:none!important;transition:none!important;scroll-behavior:auto!important}}
@media(max-width:768px){.topbar{padding:0 12px;gap:6px}.topbar-search{display:none}.topbar-quota{display:none}.topbar-nav{margin-left:auto;gap:0}.topbar-nav .btn{width:32px;min-width:32px;padding:0;font-size:13px}.topbar-nav .btn span:nth-child(2){display:none}.topbar-brand{font-size:12px}.brand{padding-top:62px}#projects{padding:68px 16px 16px}.home-head{margin-bottom:16px}.project-detail-head{gap:7px;padding:10px}.project-detail-head h1{font-size:16px}.project-detail-head>small{display:none}.project-workspace{gap:8px}.project-workspace>.project-pane{padding:12px}}
/* === restyle: impostazioni a sezioni + chip + tool marquee + mobile === */
dialog.wide{width:min(1400px,96vw);max-height:92vh;overflow:auto}
.setsec{border:1px solid var(--border);border-radius:var(--r);padding:10px 14px;margin:0 0 12px;background:var(--surface-2)}
.setsec>summary{cursor:pointer;font-weight:600;user-select:none;list-style:none;display:flex;gap:.5rem;align-items:center}
.setsec>summary::-webkit-details-marker{display:none}
.setsec[open]>summary{margin-bottom:10px}
dialog{position:relative}
.dlg-x{position:absolute;top:10px;right:10px;width:32px;height:32px;border-radius:8px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);display:grid;place-items:center;cursor:pointer}
.tstat{display:inline-flex;align-items:center;gap:4px;margin-left:10px;white-space:nowrap}
.tstat .mico{width:13px;height:13px}
.quota-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:10px}
.qcard{background:var(--surface);border:1px solid var(--border);border-radius:var(--r);padding:10px 12px;display:flex;flex-direction:column;gap:6px}
.qcard>b{font-size:15px}.qcard small{color:var(--muted)}
.qwin{display:grid;grid-template-columns:auto 1fr auto;gap:.5rem;align-items:center;font-size:.85rem}
.qwin small{grid-column:1/-1;color:var(--muted)}
.qbar{height:8px;border-radius:999px;background:var(--border);overflow:hidden}
.qbar i{display:block;height:100%;background:linear-gradient(90deg,var(--accent),var(--accent-hover));border-radius:999px}
.metachips{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;margin:.25rem 0}
.chip{display:inline-flex;align-items:center;gap:.32rem;padding:.18rem .6rem;border-radius:999px;background:var(--surface-2);border:none;font-size:calc(.78rem - 3px);color:var(--text);white-space:nowrap}
.chip b{font-weight:600}
.tchip{position:relative;display:flex;align-items:center;gap:.45rem;max-width:100%;overflow:hidden;border:1px solid var(--border);border-radius:999px;background:var(--surface-2);padding:.22rem .75rem;margin:.15rem 0;cursor:pointer}
.tchip .tico{flex:none}
.tchip .tmq{flex:1;min-width:0;overflow:hidden;white-space:nowrap;font-size:.8rem;color:var(--muted)}
.tchip .tmq>span{display:inline-block}
.tchip.run .tmq>span{animation:tmq 16s linear infinite}
@keyframes tmq{0%,12%{transform:translateX(0)}55%,100%{transform:translateX(calc(-100% + 140px))}}
.tchip::after{content:"";position:absolute;inset:0;border-radius:999px;pointer-events:none;background:linear-gradient(100deg,transparent 30%,rgb(255 255 255/.13) 50%,transparent 70%);transform:translateX(-110%);animation:tshine 4s ease-in-out infinite}
@keyframes tshine{55%{transform:translateX(0)}100%{transform:translateX(110%)}}
.tchip .ttok{flex:none;font-size:.72rem;color:var(--muted)}
.tchip.open{flex-wrap:wrap;border-radius:var(--r)}
.tchip.open .tmq,.tchip.open::after{display:none}
.tchip pre{flex:1 1 100%;white-space:pre-wrap;font:12px/1.45 ui-monospace,monospace;color:var(--text);margin:.3rem 0 0;max-height:200px;overflow:auto}
@media (max-width:768px){
  body{font-size:13px}
  .home-head h1{font-size:1.15rem;margin:.2rem 0}
  .home-head{flex-direction:column;gap:.4rem;align-items:flex-start}
  .home-head>div:last-child{display:flex;flex-wrap:wrap;gap:.3rem}
  .home-head .btn{padding:.3rem .5rem;font-size:.8rem}
  .project-detail-head{padding:.5rem 0}
  .project-detail-head h1{font-size:1.05rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%}
  .project-detail-head .project-meta{font-size:.72rem;flex-wrap:wrap}
  dialog.wide{width:98vw;max-height:94vh;padding:12px}
  .metachips{gap:.3rem}.chip{font-size:.72rem;padding:.14rem .5rem}
}
/* task view riorganizzata (30/10): back dopo il titolo, 3 mini-chip, resto in details */
.chat-title{display:flex;align-items:center;gap:8px}
.chat-title #backb2{display:inline-flex}
#chat{position:relative}
main{position:relative}
.mini-chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}
.mini-chips .badge{font-size:.68rem;padding:.1rem .5rem}
.head .actions{display:flex;gap:6px;margin-top:8px;flex-wrap:wrap}
.fabs{position:fixed;right:14px;bottom:14px;display:flex;flex-direction:column;gap:10px;z-index:60}
.fabs button{width:47px;height:47px;border-radius:50%;border:1px solid var(--border);background:var(--accent);color:#fff;display:grid;place-items:center;box-shadow:var(--shadow);cursor:pointer;padding:0}
.fabs .mico{width:20px;height:20px;color:#fff}
@media(max-width:768px){.fabs{bottom:24px}}
.tabs button{font-size:1.05rem;font-weight:600}
section .grip,main .grip{position:absolute;top:0;bottom:0;width:8px;cursor:col-resize;z-index:5;left:-4px}
section .grip:hover,main .grip:hover{background:var(--accent)44}
@media(max-width:768px){
  .topbar-brand{display:none}
  .topbar-nav .btn{padding:0 7px}
  .chat-title{position:sticky;top:52px;z-index:30;background:var(--bg);padding:6px 0}
  .hint{display:none}
  section{width:100vw !important}
}
</style></head><body>
<header class="topbar"><span class="topbar-brand">◈ Agent Dashboard</span><input id="q" class="topbar-search" placeholder="Cerca compiti…" oninput="renderList()"><small id="top" class="topbar-stats">…</small><div id="nav-quota" class="topbar-quota"></div><nav class="topbar-nav"><button class="btn btn-ghost" id="b-proj" title="Progetti" onclick="showProjects()"></button><button class="btn btn-ghost" id="b-all" title="Tutti i compiti" onclick="showAllTasks()"></button><button class="btn btn-ghost" id="b-ana" title="Analytics" onclick="toggleAna(true)"></button><button class="btn btn-ghost" id="b-set" title="Impostazioni" onclick="openSettings()"></button></nav></header>
<aside>
  <div class="proj" id="proj"></div>
  <button class="btn btn-primary" onclick="openNew()">＋ Nuovo compito</button>

  <div class="filters" id="filters"></div>
  <select id="sort" class="sort" title="Ordina la lista">
    <option value="num-asc">Numero ↑</option>
    <option value="num-desc">Numero ↓</option>
    <option value="end-desc">Ultima risposta ↓</option>
    <option value="end-asc">Ultima risposta ↑</option>
    <option value="title">Titolo A→Z</option>
  </select>
  <div id="list"></div>
</aside>
<main>
 <div class="grip" id="listgrip" title="Trascina per allargare/restringere la lista"></div>
 <div id="chat">
  <div class="chat-title"><button class="btn btn-ghost" id="backb2" onclick="showList()" title="Torna all'elenco">←</button><span id="nav-title">Agent Dashboard</span></div>
  <div class="head" id="head"><h2>Seleziona un compito</h2><div class="meta"></div></div>
  <div id="conv"><div class="empty">Nessun compito selezionato</div></div>
 </div>
 <div id="ana"></div>
</main>
<div class="fabs"><button id="fab" title="Dettagli / Report / Review" onclick="openDrawer()"></button><button id="fabcorr" title="Correzione per l'agente" onclick="$('cdlg').showModal()"></button></div>
<section>
  <div class="grip" id="sidegrip" title="Trascina per allargare/restringere"></div>
  <div class="drawer-head"><span id="drawer-title">Task</span><span style="margin-left:auto;display:flex;gap:6px"><button class="btn btn-ghost" id="sidecol" title="Collassa / espandi il pannello" onclick="collapseSide()"></button><button class="btn btn-ghost" onclick="closeDrawer()" aria-label="Chiudi">✕</button></span></div>
  <div class="tabs"><button class="on" data-t="info">Details</button><button data-t="rep">Report</button>
  <button data-t="rev">Review</button></div>
  <div id="side"></div>
</section>
<dialog id="cdlg" onclick="if(event.target===this)this.close()"><form method="dialog" id="cf">
  <h3 style="margin-top:0">Correzione per l'agente</h3>
  <textarea id="corr" placeholder="Il compito riparte con questa nota… (Ctrl+Invio)"></textarea>
  <div class="row"><button class="btn btn-secondary" value="cancel" formnovalidate>Annulla</button><button class="btn btn-primary" id="sendb" value="ok" disabled>Invia</button></div></form></dialog>
<dialog id="dlg" onclick="if(event.target===this)this.close()"><form method="dialog" id="fn">
  <h3 style="margin-top:0">Nuovo compito</h3>
  <label>Titolo</label><input id="nt" required placeholder="es. Wi-Fi: controlla il clock di riferimento">
  <label>Progetto</label><select id="nproject"><option value="">Senza progetto</option></select>
  <label>Categoria (facoltativa)</label><input id="nc" placeholder="es. GPU, batteria, manutenzione">
  <div class="two"><div><label>Priorità</label><select id="np"><option value="2">alta</option><option value="1" selected>normale</option><option value="0">bassa</option></select></div>
  <div><label>Chi lo esegue</label><select id="ne"></select></div></div>
  <label>Istruzioni (file, righe, report da scrivere dentro la cartella dati, tra apici inversi)</label>
  <textarea id="nb" required></textarea>
  <div class="row"><button class="btn btn-secondary" value="cancel" formnovalidate>Annulla</button>
  <button class="btn btn-primary" value="ok">Crea e avvia</button></div></form></dialog>
<dialog id="rdlg" onclick="if(event.target===this)this.close()"><form method="dialog" id="fr">
  <h3 style="margin-top:0" id="rt">Riprova</h3>
  <div class="hint" style="margin-bottom:10px">Il compito riparte così com'è, senza note. Se c'è già una coda attiva parte appena si libera un posto.</div>
  <div class="two"><div><label>Chi lo esegue</label><select id="re"></select></div>
  <div><label>Passi massimi (5–80)</label><input id="rs" type="number" min="5" max="80" step="1"></div></div>
  <div class="row"><button class="btn btn-secondary" value="cancel" formnovalidate>Annulla</button>
  <button class="btn btn-primary" value="ok">Riprova</button></div></form></dialog>
<dialog id="sdlg" class="wide" onclick="if(event.target===this)this.close()"><form method="dialog" id="fs">
  <button type="button" class="dlg-x" onclick="$('sdlg').close()" title="Chiudi"><svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18M6 6l12 12"/></svg></button>
  <h3 style="margin-top:0">Impostazioni</h3>
  <details class="setsec" open><summary><svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9 7 7M17 17l2.1 2.1M19.1 4.9 17 7M7 17l-2.1 2.1"/></svg> Generale</summary><div class="two"><div><label>Titolo</label><input id="s_title"></div>
  <div><label>Aggiornamento (secondi)</label><input id="s_refresh" type="number" min="1" max="60"></div>
  <div><label>Tema</label><select id="s_theme"><option value="dark">scuro</option><option value="light">chiaro</option></select></div></div></details>
  <details class="setsec" open><summary><svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 6h12v12H6ZM9 9h6v6H9ZM9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/></svg> Modelli, giudice e squadre</summary>
  <div class="two"><div><label>Modello giudice (revisioni)</label><select id="s_judge"></select></div>
  <div><label>Compiti API in parallelo (massimo)</label><select id="s_par"><option value="max">Al massimo: un compito per ogni modello disponibile</option><option value="1">1</option><option value="2">2</option><option value="3">3</option><option value="4">4</option><option value="5">5</option><option value="6">6</option><option value="8">8</option><option value="10">10</option><option value="12">12</option><option value="16">16</option></select></div></div>
  <div class="two"><div><label>Squadra di modelli per compito: frontier / grandi / piccoli</label><div style="display:flex;gap:6px"><input id="s_tf" type="number" min="0" max="6" title="frontier"><input id="s_tl" type="number" min="0" max="6" title="grandi"><input id="s_ts" type="number" min="0" max="6" title="piccoli"></div></div>
  <div><label>Ripiego se una CLI è al limite (in ordine)</label><input id="s_fb" placeholder="cli:codex, cli:claude"></div></div>
  <label>Classi dei modelli (una riga: modello = frontier | large | small)</label><textarea id="s_tiers" rows="5" placeholder="qwen3.8-max = frontier"></textarea>
  <label>Priorità modelli singoli (uno per riga; trascina per riordinare)</label><div id="model-priority" class="project-grid"></div>
  <div class="hint">Usage da /v1/usage; benchmark e dati non pubblicati mostrati come n/d. I limiti locali vengono configurati per il modello quando l'esecutore li supporta.</div>
  <h4>Modelli in abbonamento (CLI)</h4>
  <div id="s_cli"></div>
  <div id="s_cli_live"></div>
  <div class="hint">Il tetto percentuale si applica al tetto token. Se un limite è attivo ma usage manca dai log, la CLI resta esclusa e il giudice passa al prossimo modello. Una CLI attiva può fare da giudice o eseguire un compito intero (menu "Chi lo esegue").</div></details>
  <details class="setsec" open><summary><svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3 4 7l4 4M4 7h16M16 21l4-4-4-4M20 17H4"/></svg> Fallback API → CLI</summary>
  <label><input type="checkbox" id="s_af_en" style="width:auto"> Se una task colleziona troppi log di cooldown sui modelli API, passala a una CLI (la coda la rilancia sull'esecutore scelto)</label>
  <div class="two"><div><label>Attese in cooldown prima del passaggio (per task)</label><input id="s_af_cd" type="number" min="1" max="120"></div>
  <div><label>Workdir di default per le task senza workdir (vuoto = non assegnare)</label><input id="s_af_wd" placeholder="/percorso/del/progetto"></div></div>
  <label>Ordine di ripiego (trascina per riordinare; vince il primo client libero)</label><div id="api-fb-order" class="project-grid"></div>
  <div class="hint">Il runner conta i log "api wait: modelli in cooldown…" di una task: al numero impostato scrive l'esecutore in task-models.json e la coda/watchdog rilancia il compito sulla prima CLI libera di questa lista. Predefinito: Vibe → Codex → Claude. Le CLI al limite d'uso (cli-limits.json o quota piano al 100%) vengono saltate. Una CLI esegue solo task con workdir (task-workdirs.json): se manca, il runner assegna quella di default qui sopra (utile per le task "semplice"); senza workdir di default la task resta su API.</div></details>
  <details class="setsec" open><summary><svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 17l6-5-6-5M12 19h8"/></svg> Router — CLI sui client (SSH)</summary>
  <label>Alias SSH autorizzati (separati da virgola; definiti in ssh_config sul controller, senza user@)</label><input id="s_remote_hosts">
  <div id="router-status" class="hint">Prova un alias: il controller apre SSH e il worker risponde sul client (worker in /opt/agent-dashboard/remote-worker.py o ~/agent-dashboard/remote-worker.py, chiave e known_hosts dai dati).</div>
  <div class="row" id="router-tests"></div></details>
  <details class="setsec"><summary><svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20ZM12 8v8M8.5 10.5 12 8l3.5 2.5"/></svg> Quote dei piani (chat, Claude, Codex, Mistral)</summary>
  <div id="s_quota" class="quota-grid"><span class="hint">Carico le quote… (codexbar sul client via router; Mistral dal dump/quota della CLI vibe)</span></div>
  <div class="hint">Le finestre al 100% mettono in pausa i compiti di quella CLI. Fonte: codexbar via router, vibe-quota.py per Mistral.</div></details>
  <details class="setsec" open><summary><svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2Z"/></svg> Progetti e cartelle</summary>
  <label>Cartella del progetto (per git)</label><input id="s_wd" placeholder="vuoto = cartella sopra i dati">
  <label>Radici per la scansione dei progetti (un percorso per riga)</label><textarea id="s_roots" style="height:75px"></textarea>
  <label>Progetti fissati (nome mostrato | cartella, uno per riga)</label><textarea id="s_pinned" style="height:90px" placeholder="nome | /percorso/del/progetto"></textarea>
  <label>Cartelle aggiuntive consentite agli strumenti di lettura (un percorso per riga)</label><textarea id="s_work_roots" style="height:75px"></textarea>
  <div class="two"><div><label>Profondità massima</label><input id="s_depth" type="number" min="1" max="12"></div><div><label>Esclusioni (separate da virgola)</label><input id="s_excludes"></div></div></details>
  <details class="setsec" open><summary><svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 2l-2 2m-7.6 7.6a5.5 5.5 0 1 1-7.8 7.8 5.5 5.5 0 0 1 7.8-7.8Zm0 0L19 3m-3.5 3.5L19 3"/></svg> Integrazioni e chiavi</summary>
  <label><input id="s_claude_send" type="checkbox" style="width:auto"> Abilita invio Claude dalla dashboard (modificabile solo da localhost)</label>
  <label><input id="s_judge_cli" type="checkbox" style="width:auto"> Abilita chat master con giudici CLI (modificabile solo da localhost; LAN richiede PIN e conferma)</label>
  <label>URL Forgejo (facoltativo; usato per riconoscere il provider)</label><input id="s_forgejo" placeholder="https://git.example.org">
  <label>Endpoint FreeLLMAPI (vuoto = disattivo)</label><input id="s_freellm" placeholder="http://127.0.0.1:8000"><button type="button" class="btn" id="freellm-test">Prova connessione / aggiorna usage</button><div id="freellm-status" class="hint"></div>
  <label>Chiave API (gateway dei modelli) <span id="s_keyhint"></span></label>
  <input id="s_key" type="password" autocomplete="off" placeholder="lascia vuoto per non cambiarla"></details>
  <div class="row"><button class="btn btn-secondary" value="cancel" formnovalidate>Annulla</button>
  <button class="btn btn-primary" value="ok">Salva</button></div></form></dialog>
<div id="toast"></div>
<div id="projects"><header class="home-head"><div><h1 id="home-title">Progetti</h1><p>Repository e attività del tuo spazio di lavoro</p><div id="project-quota" class="top-quota"></div></div><div><button class="btn" onclick="toggleProjectView()" id="project-view-toggle">☷ Lista</button><button class="btn" onclick="showAllTasks()">Tutti i compiti</button><button class="btn" onclick="toggleAna(true)">📊 Analytics</button><button class="btn" onclick="openSettings()">⚙ Impostazioni</button></div></header><div id="project-proposal" class="proposal"></div><div id="project-list" class="project-grid"><span class="skeleton"></span><span class="skeleton"></span></div></div>
<script>
let jobs=[],sel=null,det=null,tab="info",filt="tutti",jump=true,conf={},cli={},apim=[],timer=null,anaSort="quality",logData=null,logTask=null,logWrap=true,logAuto=true,activeProject="";
/* resize side panel (desktop): drag the grip on its left edge */
(function(){const lg=document.getElementById("listgrip");if(lg){const root=document.documentElement;root.style.setProperty("--listw",localStorage.getItem("listw")||"300px");let dr=false;lg.addEventListener("mousedown",e=>{dr=true;e.preventDefault()});window.addEventListener("mousemove",e=>{if(!dr)return;const w=Math.min(innerWidth*0.5,Math.max(180,e.clientX));root.style.setProperty("--listw",w+"px")});window.addEventListener("mouseup",()=>{if(dr){dr=false;localStorage.setItem("listw",root.style.getPropertyValue("--listw"))}})}})();
(function(){const sg=document.getElementById("sidegrip");if(!sg)return;
  const root=document.documentElement;
  root.style.setProperty("--sidew",localStorage.getItem("sidew")||"360px");
  let drag=false;
  sg.addEventListener("mousedown",e=>{drag=true;e.preventDefault()});
  window.addEventListener("mousemove",e=>{if(!drag)return;const w=Math.min(innerWidth*0.6,Math.max(240,innerWidth-e.clientX));root.style.setProperty("--sidew",w+"px")});
  window.addEventListener("mouseup",()=>{if(drag){drag=false;localStorage.setItem("sidew",root.style.getPropertyValue("--sidew"))}});
})();
const $=id=>document.getElementById(id);
const phone=()=>matchMedia("(max-width:768px)").matches;
let projectCache=[];
function projectCookieRead(){try{const v=document.cookie.split('; ').find(x=>x.startsWith('agent_projects='));return v?JSON.parse(decodeURIComponent(v.split('=').slice(1).join('='))):null}catch(e){return null}}
function projectCookieWrite(ps){try{const compact=ps.map(p=>({id:p.id,name:p.name,path:p.path,pinned:p.pinned,public_copy:p.public_copy,git:{branch:p.git.branch,base_branch:p.git.base_branch,agent_working:p.git.agent_working,dirty:p.git.dirty,provider:p.git.provider,remote:p.git.remote,sync:p.git.sync},tasks:Array(p.tasks?.length||0),last_commit:p.last_commit}));let value=encodeURIComponent(JSON.stringify(compact));if(value.length>3600)value=encodeURIComponent(JSON.stringify(compact.slice(0,5)));document.cookie='agent_projects='+value+'; Max-Age=300; Path=/; SameSite=Strict'}catch(e){}}
function projectSync(g){if(!g||!g.sync)return'';const s=g.sync;let href=g.remote||'';if(href.startsWith('git@'))href='https://'+href.slice(4).replace(':','/');else if(href.startsWith('ssh://git@'))href='https://'+href.slice(10);const remote=/^https?:\/\//.test(href)?`<a href="${esc(href)}" target="_blank" rel="noopener">${esc(g.provider||'Git')}</a>`:esc(g.provider||'Git');if(s.ahead===null)return ` <span class="project-sync-chip">${remote} · stato remoto n/d</span>`;if(!s.ahead&&!s.behind)return ` <span class="project-sync-chip sync-good">${remote} aggiornato</span>`;return ` <span class="project-sync-chip sync-warn">↑ ${s.ahead} da caricare / ↓ ${s.behind} da scaricare · ${remote}</span>`}
function renderProjectCards(){const box=$('project-list');box.className='project-grid'+(projectView==='list'?' project-list-mode':'');box.innerHTML=projectCache.map((p,i)=>`<article class="project-card" style="animation-delay:${Math.min(i,8)*25}ms;--project-color:${['#6366f1','#22c55e','#f59e0b','#ef4444','#818cf8'][i%5]}" onclick="openProject(${JSON.stringify(p.id).replaceAll('"','&quot;')})"><h2>${esc(p.name)}</h2><div class="project-meta">${esc(p.git.agent_working?p.git.base_branch:p.git.branch||'ramo non disponibile')} ${p.git.agent_working?'<span class="badge warn">agente al lavoro</span>':''} · ${esc(p.git.dirty?`${p.git.dirty} modificati`:'working tree pulito')}${projectSync(p.git)}</div><div class="project-activity">${esc(p.last_commit||'Nessun commit')}<br>${p.tasks.length} compiti associati</div><small title="${esc(p.path)}"><code>${esc(p.path)}</code></small></article>`).join('')||'<p>Nessun repository trovato. Configura le radici in Impostazioni.</p>'}
let projectView='grid';function toggleProjectView(){projectView=projectView==='grid'?'list':'grid';$('project-view-toggle').textContent=projectView==='list'?'▦ Schede':'☷ Lista';renderProjectCards()}
async function showProjects(){document.body.classList.add("projects");$("nav-title").textContent=conf.title||"Agent Dashboard";document.querySelector('.home-head').style.display='';$('project-proposal').style.display='';document.body.classList.remove("pick","ana");$('home-title').textContent='Progetti';const cached=projectCookieRead();if(cached){projectCache=cached;renderProjectCards()}else{$('project-list').innerHTML='<span class="skeleton"></span><span class="skeleton"></span><span class="skeleton"></span>'}try{const [d,m]=await Promise.all([fetch('/api/projects').then(r=>r.json()),fetch('/api/models').then(r=>r.json())]);modelInventory=m.models||[];renderQuota();projectCache=d.projects||[];projectCookieWrite(projectCache);renderProjectCards();await renderProposals(d.projects||[])}catch(e){if(!cached)$('project-list').textContent='Errore nel caricamento progetti'}}
async function renderProposals(projects){const m=await fetch('/api/task-projects').then(r=>r.json());const rows=Object.entries(m.proposed||{}).filter(([n])=>!m.assigned[n]).map(([num,project])=>({num,project,title:m.tasks[num]||`Compito ${num}`,doubt:(m.doubtful||[]).includes(num)}));if(!rows.length){$('project-proposal').innerHTML='';return}const grouped={};rows.forEach(r=>(grouped[r.project||'Senza progetto']||(grouped[r.project||'Senza progetto']=[])).push(r));$('project-proposal').innerHTML=`<h2>Assegnazione ai progetti</h2><div class="proposal-controls"><label><input type="checkbox" id="only-doubts"> Solo dubbi</label><span class="project-meta">${rows.length} proposte da rivedere</span><button class="btn btn-primary" id="apply-all">Conferma tutte</button></div>${Object.entries(grouped).map(([name,list])=>`<details class="proposal-group" open><summary>${esc(name)} · ${list.length} compiti</summary>${list.map(r=>`<div class="proposal-row" data-proposal-row="${esc(r.num)}" data-doubt="${r.doubt?'1':'0'}"><b>#${esc(r.num)}</b><span>${esc(r.title)}</span><span class="proposed-name">${esc(r.project)}</span><select data-proposal="${esc(r.num)}"><option value="${esc(r.project)}">${esc(r.project||'Senza progetto')}</option>${projects.filter(x=>x.name!==r.project).map(x=>`<option value="${esc(x.name)}">${esc(x.name)}</option>`).join('')}<option value="">Senza progetto</option></select><button class="btn save-proposal" data-num="${esc(r.num)}">Conferma</button></div>`).join('')}</details>`).join('')}`;const doubt=()=>{const on=$('only-doubts').checked;document.querySelectorAll('[data-proposal-row]').forEach(row=>row.hidden=on&&row.dataset.doubt!=='1')};$('only-doubts').onchange=doubt;document.querySelectorAll('[data-proposal]').forEach(x=>x.onchange=()=>{const row=x.closest('[data-proposal-row]');row.querySelector('.proposed-name').textContent=x.value||'Senza progetto';});const apply=async nums=>{const data=nums.map(num=>({num,project:document.querySelector(`[data-proposal="${CSS.escape(num)}"]`).value}));const r=await post('/api/task-projects/apply',{rows:data});if(r.ok){toast('Assegnazioni salvate');showProjects()}else toast(r.d.error)};$('apply-all').onclick=()=>apply(rows.map(r=>r.num));document.querySelectorAll('.save-proposal').forEach(b=>b.onclick=()=>apply([b.dataset.num]));}
function hideProjects(){document.body.classList.remove('projects');showAllTasks()}
function showAllTasks(){document.body.classList.remove('projects');document.body.classList.remove('pick');$("nav-title").textContent=conf.title||"Agent Dashboard";renderList()}
function openSettings(){openSettingsDialog()}
let projectData=null,projectTask=null,projectDocs=[],projectDoc=0,projectSort='newest';
async function openProject(id){try{activeProject=id;document.querySelector('.home-head').style.display='none';$('project-proposal').style.display='none';$('projects').scrollTop=0;const [models,d]=await Promise.all([fetch('/api/models').then(r=>r.json()),fetch('/api/project?path='+encodeURIComponent(id)).then(r=>r.json())]);modelInventory=models.models||[];projectData=d;projectDocs=d.readmes||[];const box=$('project-list'),counts=d.task_counts||{};box.className='project-detail';box.innerHTML=`<button class="btn" onclick="showProjects()">← Progetti</button><header class="project-detail-head"><h1>${esc(d.name||d.git.name||id)}</h1><div class="project-meta"><code>${esc(d.git.agent_working?d.git.base_branch:d.git.branch||'ramo non disponibile')}</code> ${d.git.agent_working?'<span class="badge warn">agente al lavoro</span>':''} · ${d.git.dirty?'● '+d.git.dirty+' modificati':'✓ working tree pulito'} · ${d.git.commits||0} commit${projectSync(d.git)}</div><div class="proposal-controls"><span class="badge warn">${counts['in corso']||0} in corso</span><span class="badge ok">${counts.fatto||0} fatti</span><span class="badge bad">${counts.scartato||0} scartati</span></div><small><code>${esc(id)}</code></small></header><div class="project-workspace" id="project-workspace"><section class="project-pane project-task-list"><h2>Compiti <button class="btn btn-primary" onclick="projectNewTask()">＋</button></h2><div class="project-filters"><select id="project-sort"><option value="newest">Recenti</option><option value="oldest">Meno recenti</option><option value="title">Titolo</option><option value="category">Categoria</option></select><select id="project-category"><option value="">Tutte le categorie</option></select><input type="date" id="project-date" aria-label="Dalla data"></div><div id="project-task-list"></div></section><section class="project-pane project-task-detail" id="project-task-detail"><p class="project-meta">Seleziona un compito per vedere dettagli e chat.</p></section><section class="project-pane project-doc-pane"><div class="project-right-tabs"><button class="btn" data-right="chat">Chat master</button><button class="btn" data-right="claude">Claude</button><button class="btn" data-right="doc">README</button></div><div id="project-right-chat"><label>Modello</label><select id="master-executor"><option value="auto">Automatico (priorità)</option>${modelInventory.map(x=>`<option value="${esc(x.id)}" ${x.state!=='disponibile'&&!(x.kind==='CLI'&&x.state==='n/d')?'disabled':''}>${esc(x.id)} · ${esc(x.state)} — ${esc(x.reason)} · quota ${esc(String(x.used??'n/d'))} / ${esc(String(x.limit||'n/d'))}</option>`).join('')}</select><label>Impegno</label><select id="master-effort"><option value="">Predefinito</option><option value="low" disabled>Basso · non supportato</option><option value="medium" disabled>Medio · non supportato</option><option value="high" disabled>Alto · non supportato</option><option value="xhigh" disabled>Molto alto · non supportato</option><option value="max" disabled>Massimo · non supportato</option></select><div id="master-quota" class="quota-box"></div><div id="master-chat"></div><textarea id="master-prompt" placeholder="Parla con il giudice…"></textarea><button id="master-send" class="btn btn-primary">Invia</button></div><div id="project-right-claude" hidden><h3>Claude collegato al progetto</h3><div id="sessions"><span class="skeleton"></span></div></div><div id="project-right-doc" hidden><select id="project-doc-select"></select><div id="project-doc" class="md readme-md"></div></div></section><div class="resize-grip" data-resize="0"></div><div class="resize-grip" data-resize="1"></div></div>`;
const categories=[...new Set((d.tasks||[]).map(t=>t.category).filter(c=>c&&c.toLowerCase()!=='nuovo'))];$('project-category').innerHTML='<option value="">Tutte le categorie</option>'+categories.map(c=>`<option>${esc(c)}</option>`).join('');$('project-sort').onchange=()=>{projectSort=$('project-sort').value;renderProjectTasks()};$('project-category').onchange=renderProjectTasks;$('project-date').onchange=renderProjectTasks;renderProjectTasks();$('project-doc-select').innerHTML=projectDocs.map((x,i)=>`<option value="${i}">${esc(x.name)}</option>`).join('')||'<option>Nessun README</option>';const showDoc=()=>{projectDoc=+$('project-doc-select').value;const x=projectDocs[projectDoc];$('project-doc').innerHTML=x?md(x.text):'<p class="project-meta">Nessun README Markdown locale</p>'};$('project-doc-select').onchange=showDoc;showDoc();document.querySelectorAll('[data-right]').forEach(b=>b.onclick=()=>switchProjectRight(b.dataset.right));switchProjectRight('chat');setupPaneExpand();enableProjectResize();const history=await fetch('/api/project/chat?path='+encodeURIComponent(id)).then(r=>r.json());renderMaster(history.messages||[]);$('master-send').onclick=async()=>{const prompt=$('master-prompt').value.trim(),executor=$('master-executor').value,effort=$('master-effort').value;if(!prompt)return;if(executor.startsWith('cli:')&&!confirm('Inviare questo messaggio al giudice CLI?'))return;const r=await post('/api/project/chat',{project:id,executor,prompt,effort,confirm:executor.startsWith('cli:')});if(!r.ok){toast(r.d.error);return}$('master-prompt').value='';const poll=async()=>{const x=await fetch('/api/project/chat/'+r.d.run_id).then(q=>q.json());if(['done','error'].includes(x.status)){const h=await fetch('/api/project/chat?path='+encodeURIComponent(id)).then(q=>q.json());renderMaster(h.messages||[]);if(x.error)toast(x.error)}else setTimeout(poll,500)};poll()};$('master-executor').onchange=syncMasterEffort;syncMasterEffort();const ss=await fetch('/api/claude/sessions?project='+encodeURIComponent(id),{headers:pinHdr()}).then(r=>r.json());$('sessions').innerHTML=`<div class="claude-connect"><b>Claude · quota ${esc(String(modelInventory.find(x=>x.id==='cli:claude')?.quota?.windows?.[0]?.pct??'n/d'))}%</b><p>${ss.enabled?'Invio attivo su questa dashboard':'Invio spento: abilitalo da localhost nelle Impostazioni'}</p>${(ss.sessions||[]).map(x=>`<button class="btn session-open ${[].concat(ss.linked||[]).includes(x.id)?'btn-primary':''}" data-id="${esc(x.id)}">${esc(x.title)} · ${new Date(x.mtime*1000).toLocaleDateString('it')} ${[].concat(ss.linked||[]).includes(x.id)?' · collegata':''}</button>`).join('')||'Nessuna sessione di questo progetto'}</div>`;document.querySelectorAll('.session-open').forEach(b=>b.onclick=()=>showSession(b.dataset.id));}catch(e){toast('Progetto non disponibile')}}
function switchProjectRight(which){$('project-right-chat').hidden=which!=='chat';$('project-right-claude').hidden=which!=='claude';$('project-right-doc').hidden=which!=='doc';document.querySelectorAll('[data-right]').forEach(b=>b.classList.toggle('btn-primary',b.dataset.right===which))}
function renderQuota(){const box=$('master-quota');const rows=modelInventory.filter(x=>x.kind==='CLI'&&(x.state!=='non disponibile'||x.quota));
  if(box)box.innerHTML=rows.map(x=>{const q=x.quota;const bars=q?q.windows.map(w=>`<div class="qwin"><span>${esc(w.label)}</span><span class="qbar"><i style="width:${Math.min(100,w.pct)}%;background:${w.pct>=90?'var(--bad)':w.pct>=70?'var(--warn)':'var(--ok)'}"></i></span><b>${w.pct}%</b></div>`).join(''):`<div class="qwin"><span>quota piano n/d</span></div>`;
    return `<div class="qrow">${mi(x.id,1)}<div class="qmain"><div class="qname">${esc(x.id.replace('cli:',''))}${q&&q.plan?` · ${esc(q.plan)}`:''}<small>${typeof x.used==='number'?fmt(x.used)+' token dalla coda':''}</small></div>${bars}${q&&q.pace?`<small class="qpace">${esc(q.pace)}</small>`:''}</div></div>`}).join('')||'';
  const top=$('top-quota'),projectTop=$('project-quota'),navTop=$('nav-quota');const compact=rows.map(x=>{const w=x.quota?.windows?.[0];return `<span class="top-q">${mi(x.id,1)} ${esc(x.id.replace('cli:',''))} ${w?w.pct+'%':'n/d'}${w?`<i style="width:${w.pct}%"></i>`:''}</span>`}).join('');if(top)top.innerHTML=compact;if(projectTop)projectTop.innerHTML=compact;if(navTop)navTop.innerHTML=compact;}
function togglePane(el){if(!el)return;const on=el.classList.toggle('is-fullscreen');document.body.classList.toggle('pane-fullscreen',on);const b=el.querySelector('.pane-expand');if(b)b.textContent=on?'⤡':'⤢';}
function setupPaneExpand(){document.querySelectorAll('#project-workspace>.project-pane').forEach(p=>{if(p.querySelector('.pane-expand'))return;const target=p.querySelector(':scope > h2')||p;const close=document.createElement('button');close.className='pane-close';close.type='button';close.title='Chiudi pannello';close.setAttribute('aria-label','Chiudi pannello');close.textContent='×';close.onclick=()=>{const collapsed=p.classList.toggle('is-collapsed');close.textContent=collapsed?'›':'×';close.title=collapsed?'Mostra pannello':'Chiudi pannello'};target.appendChild(close);const b=document.createElement('button');b.className='pane-expand';b.type='button';b.title='Espandi pannello';b.setAttribute('aria-label','Espandi pannello');b.textContent='⤢';b.onclick=()=>togglePane(p);target.appendChild(b)});}
document.addEventListener('keydown',e=>{if(e.key==='Escape'){const p=document.querySelector('.project-pane.is-fullscreen');if(p)togglePane(p)}});
function syncMasterEffort(){renderQuota();const model=$('master-executor').value,effort=$('master-effort');for(const option of effort.options){const v=option.value;let supported=!v;if(model==='cli:claude')supported=!v||['low','medium','high','xhigh','max'].includes(v);else if(model==='cli:codex')supported=!v||['low','medium','high'].includes(v);else if(model!=='auto'&&!model.startsWith('cli:')&&/(gpt|o1|o3|o4|reasoning)/i.test(model))supported=!v||['low','medium','high'].includes(v);option.disabled=!supported;option.textContent=v?`${v[0].toUpperCase()+v.slice(1)} · ${supported?'supportato':'non supportato'}`:'Predefinito'}if(effort.selectedOptions[0]?.disabled)effort.value=''}
function renderProjectTasks(){if(!projectData)return;const cat=$('project-category').value,date=$('project-date').value;let tasks=(projectData.tasks||[]).filter(t=>(!cat||(t.category||'nuovo')===cat)&&(!date||t.mtime*1000>=new Date(date).getTime()));tasks.sort((a,b)=>projectSort==='oldest'?a.num-b.num:projectSort==='title'?a.title.localeCompare(b.title):projectSort==='category'?(a.category||'nuovo').localeCompare(b.category||'nuovo')||b.num-a.num:b.num-a.num);$('project-task-list').innerHTML=tasks.map(t=>`<button class="project-task-row ${projectTask===t.num?'selected':''}" onclick="openProjectTask(${t.num})"><b>#${t.num} · ${esc(t.title.replace(/^Compito \\d+\\s*[—-]\\s*/,''))}</b><small>${esc(t.state)}${t.category&&t.category.toLowerCase()!=='nuovo'?' · '+esc(t.category):''} · ${ago(t.mtime)}</small></button>`).join('')||'<p>Nessun compito corrisponde ai filtri.</p>'}
async function openProjectTask(num){
 projectTask=num;renderProjectTasks();const d=await fetch('/api/job/'+num).then(r=>r.json());const s=d.summary,closed=s.state==='fatto'||s.discarded||s.kind==='SCARTATO';
 const chat=closed?'':`<h3>Chat del compito</h3><div class="project-task-chat">${(d.events||[]).map(e=>e.msg?`<article class="project-task"><b>${esc(e.picked||e.model||'modello')}</b><div class="md">${md((e.msg.content||'').trim())}</div></article>`:e.tool?`<details class="project-task"><summary>${words(e.tool,e.args)}</summary><pre>${esc(e.result||'')}</pre></details>`:'').join('')||'<p>La chat apparirà quando il compito avrà iniziato.</p>'}</div>`;
 const reports=d.reports?.length?`<h3>Report</h3>${d.reports.map(x=>`<details><summary>${esc(x.path)} ${x.discarded?'· scartato':''}</summary><div class="md">${md(x.text||'')}</div></details>`).join('')}`:'';
 const review=d.review?.verdict?`<h3>${esc(d.review.verdict)}</h3><div class="md">${md(d.review.text||'')}</div>`:'';
 const bodyText=d.text.replace(/^#\s*.*(?:\n|$)/,'');$('project-task-detail').innerHTML=`<header class="project-task-head"><h2>#${s.num} · ${esc(s.title)}</h2>${projectSync((d.project||{}).git||{})}<p>${badge(s.state)} · ${s.steps} passi · ${fmt(s.tokens)} token</p>${closed?`<button class="btn btn-primary" onclick="reopenProjectTask(${s.num})">↻ Riapri compito</button>`:''}</header><div class="md project-task-body">${md(bodyText)}</div>${chat}${reports}${review}`
}
async function reopenProjectTask(num){const r=await post('/api/retry',{num});if(!r.ok){toast(r.d.error);return}toast('Compito riaperto: '+r.d.result);await loadJobs();openProject(activeProject)}
function projectNewTask(){const title=prompt('Titolo del compito');if(!title)return;const category=prompt('Categoria facoltativa (es. GPU, batteria)')||'';const body=prompt('Istruzioni del compito')||'';post('/api/new',{title,body:(category?'Categoria: '+category+'\n\n':'')+body,project:projectData.name}).then(async r=>{if(!r.ok){toast(r.d.error);return}toast('Compito #'+r.d.num+' creato');await loadJobs();openProject(activeProject)})}
function enableProjectResize(){const workspace=$('project-workspace');let widths=[30,38,32];try{const saved=JSON.parse(localStorage.getItem('projectWidths')||'null');if(saved?.length===3)widths=saved}catch(e){}const set=()=>{workspace.style.setProperty('--project-cols',widths.map(x=>x+'fr').join(' '));const grips=workspace.querySelectorAll('.resize-grip');if(grips[0])grips[0].style.left=`calc(${widths[0]}% - 6px)`;if(grips[1])grips[1].style.left=`calc(${widths[0]+widths[1]}% - 2px)`};set();workspace.querySelectorAll('.resize-grip').forEach(g=>g.onpointerdown=e=>{e.preventDefault();const index=+g.dataset.resize,total=workspace.clientWidth;let lastX=e.clientX;const onmove=e=>{const delta=(e.clientX-lastX)/total*100;lastX=e.clientX;const next=Math.max(18,Math.min(64,widths[index]+delta));const actual=next-widths[index];widths[index]=next;widths[index+1]=Math.max(18,widths[index+1]-actual);set()};const onup=()=>{document.removeEventListener('pointermove',onmove);localStorage.setItem('projectWidths',JSON.stringify(widths))};document.addEventListener('pointermove',onmove);document.addEventListener('pointerup',onup,{once:true})})}
let modelInventory=[];function renderMaster(messages){$('master-chat').innerHTML=messages.map((m,i)=>`<article class="project-task"><b>${esc(m.role==='assistant'?'Giudice':'Tu')}</b><pre>${esc(m.text)}</pre>${m.role==='assistant'?`<button class="btn btn-primary create-from-chat" data-i="${i}">Crea compito da questo messaggio</button>`:''}</article>`).join('');$('master-chat').querySelectorAll('.create-from-chat').forEach(b=>b.onclick=async()=>{const m=messages[+b.dataset.i],title=prompt('Titolo del compito');if(!title)return;const r=await post('/api/project/task',{project:activeProject,title,body:m.text});if(r.ok){toast('Compito #'+r.d.num+' creato');openProject(activeProject)}else toast(r.d.error)})}
async function showSession(id){const d=await fetch('/api/claude/session/'+encodeURIComponent(id)+'?project='+encodeURIComponent(activeProject),{headers:pinHdr()}).then(r=>r.json());$('sessions').innerHTML=`<button class="btn" onclick="openProject(activeProject)">← Sessioni</button>${(d.events||[]).map(e=>`<article class="project-task"><b>${esc(e.role||e.name||e.type)}</b><pre>${esc(e.text||e.title||'')}</pre></article>`).join('')}<textarea id="claude-prompt" placeholder="Messaggio a Claude…"></textarea><button id="claude-send" class="btn btn-primary">Invia a Claude</button> <button id="claude-compact" class="btn btn-secondary" title="Riassume la chat: i messaggi dopo costano molto meno">Compatta</button><div id="claude-run"></div>`;$('claude-compact').onclick=()=>{if(!confirm('Compattare questa chat? Costa come un messaggio con tutto il contesto; poi la versione compatta sostituisce questa nei progetti collegati.'))return;$('claude-prompt').value='/compact';const c=window.confirm;window.confirm=()=>true;try{$('claude-send').click()}finally{window.confirm=c}};$('claude-send').onclick=async()=>{const prompt=$('claude-prompt').value;if(!prompt||!confirm('Inviare a Claude in questa sessione?'))return;const r=await post('/api/claude/send',{project:activeProject,session:id,prompt,confirm:true});if(!r.ok){toast(r.d.error);return}const run=$('claude-run');run.textContent='Invio avviato…';const poll=async()=>{const x=await fetch('/api/runs/'+r.d.run_id).then(q=>q.json());run.innerHTML=`<b>${esc(x.status)}</b><pre>${esc(x.output||x.error||'')}</pre>${x.status==='running'?'<button class="btn btn-danger" id="claude-stop">Stop</button>':''}`;const stop=$('claude-stop');if(stop)stop.onclick=()=>post('/api/runs/'+r.d.run_id+'/stop',{});if(['queued','running'].includes(x.status))setTimeout(poll,1000)};poll()}}
let pinRequired=null;async function loadPin(){try{pinRequired=(await fetch("/api/pin").then(r=>r.json())).required}catch(e){pinRequired=false}}
function pinHdr(){let p="";try{p=localStorage.getItem("agentPin")||""}catch(e){}
  if(pinRequired!==false&&!/^(127\.0\.0\.1|localhost|\[::1\])$/.test(location.hostname)&&!p){p=prompt("PIN")||"";try{localStorage.setItem("agentPin",p)}catch(e){}}
  return {"Content-Type":"application/json","X-Pin":p}}
async function post(url,body){const r=await fetch(url,{method:"POST",headers:pinHdr(),body:JSON.stringify(body)});
  const d=await r.json().catch(()=>({error:"risposta non valida"}));
  if(r.status==403&&d.error=="pin"){try{localStorage.removeItem("agentPin")}catch(e){}d.error="PIN sbagliato"}
  return {ok:r.ok,d}}
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const ago=t=>{if(!t)return"";const d=Date.now()/1000-t;if(d<60)return Math.round(d)+" s fa";if(d<3600)return Math.round(d/60)+" min fa";if(d<86400)return Math.round(d/3600)+" h fa";return new Date(t*1000).toLocaleDateString("it")};
const dur=(a,b)=>{if(!a||!b)return"–";const s=Math.round(b-a);return s<60?s+" s":s<3600?Math.round(s/60)+" min":(s/3600).toFixed(1)+" h"};
const fmt=n=>n>=1e6?(n/1e6).toFixed(1)+"M":n>=1e3?(n/1e3).toFixed(1)+"k":String(n||0);
function toast(t){const e=$("toast");e.textContent=t;e.style.display="block";clearTimeout(toast.t);toast.t=setTimeout(()=>e.style.display="none",3500)}
const MICO={steps:"M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01",token:"M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20ZM12 8v8M8.5 10.5 12 8l3.5 2.5",dur:"M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 6v6l4 2",last:"M3 3v5h5M3.05 13A9 9 0 1 0 6 5.3L3 8M12 7v5l3 3",proj:"M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2Z",prio:"M17 11l-5-5-5 5M17 18l-5-5-5 5",model:"M6 6h12v12H6ZM9 9h6v6H9ZM9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3",effort:"M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 18a6 6 0 1 0 0-12 6 6 0 0 0 0 12ZM12 14a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z",
 tool:"M14.7 6.3a4.5 4.5 0 0 0-6 6L3 18l3 3 5.7-5.7a4.5 4.5 0 0 0 6-6L14 13l-3-3 3.7-3.7Z",
 log:"M5 3h14a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1ZM8 8h8M8 12h8M8 16h5",
 task:"M20 6 9 17l-5-5",
 checks:"M1.5 12.5l4 4 8-9M10 16.5l2.5 2.5 9-10",
 read:"M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8l-6-6ZM14 2v6h6M9 13h6M9 17h6",
 search:"M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16ZM21 21l-4.3-4.3",
 write:"M17 3a2.8 2.8 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3Z",
 run:"M4 17l6-5-6-5M12 19h8",
 think:"M9 18h6M10 21h4M12 3a6 6 0 0 0-4 10.5c.7.7 1 1.5 1 2.5h6c0-1 .3-1.8 1-2.5A6 6 0 0 0 12 3Z",
 beat:"M3 12h4l3-8 4 16 3-8h4",
 send:"M22 2 11 13M22 2l-7 20-4-9-9-4 20-7Z",
 menu:"M3 6h18M3 12h18M3 18h18",
 grid:"M3 3h7v7H3zM14 3h7v7h-7zM14 14h7v7h-7zM3 14h7v7H3z",
 chart:"M3 3v18h18M8 17V9M13 17V5M18 17v-7",
 gear:"M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9 7 7M17 17l2.1 2.1M19.1 4.9 17 7M7 17l-2.1 2.1",
 x:"M18 6 6 18M6 6l12 12",
 up:"M12 19V5M5 12l7-7 7 7",
 down:"M12 5v14M19 12l-7 7-7-7",
 arrow:"M5 12h14M12 5l7 7-7 7"};
function mico(n){return `<svg class="mico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="${MICO[n]}"/></svg>`}
const PROV=[[/claude|anthropic/i,"C","var(--warn)","claude"],[/qwen/i,"Q","var(--accent)","qwen"],[/deepseek/i,"D","var(--accent)","deepseek"],[/agnes/i,"A","var(--ok)","agnes"],
 [/gpt|openai|codex/i,"O","var(--accent)","openai"],[/mistral|devstral|ministral|codestral|magistral|pixtral|mixtral|voxtral|vibe/i,"M","var(--warn)","mistralai"],[/nemotron|nvidia/i,"N","var(--ok)","nvidia"],
 [/gemini|gemma|google/i,"G","var(--accent)","googlegemini"],[/llama|meta/i,"L","var(--accent)","meta"],[/dots/i,"•","var(--accent)"],[/kimi|moonshot/i,"K","var(--muted)"],
 [/glm|zhipu/i,"Z","var(--accent)"],[/grok|xai/i,"X","var(--surface)","x"],[/^auto$|router/i,"⚙","var(--muted)"]];
/* provider logos: Simple Icons 16.36.0 (CC0), embedded so nothing is loaded from the network;
   providers without one keep the letter; OpenAI is from 13.15.0 (later releases dropped it), Agnes is our own glyph */
const LOGO={"openai": "M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z", "agnes": "M12 2.6l9.2 18.8h-4.1l-1.7-3.8H8.6l-1.7 3.8H2.8L12 2.6zm0 8.1-2.3 5.2h4.6L12 10.7z", "claude": "m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z", "qwen": "M23.919 14.545 20.817 9.17l1.47-2.544a.56.56 0 0 0 0-.566l-1.633-2.83a.57.57 0 0 0-.49-.283h-6.207L12.487.402a.57.57 0 0 0-.49-.284H8.732a.56.56 0 0 0-.49.284L5.139 5.775h-2.94a.56.56 0 0 0-.49.284L.077 8.887a.56.56 0 0 0 0 .567L3.18 14.83l-1.47 2.545a.56.56 0 0 0 0 .566l1.634 2.83a.57.57 0 0 0 .49.283h6.205l1.47 2.545a.57.57 0 0 0 .49.284h3.266a.57.57 0 0 0 .49-.284l3.104-5.375h2.94a.57.57 0 0 0 .49-.283l1.634-2.828a.55.55 0 0 0-.004-.568M8.733.686l1.634 2.828-1.634 2.828H21.8L20.164 9.17H7.425L5.63 6.06Zm1.306 19.801-6.205-.002 1.634-2.83h3.265L2.201 6.344h3.267q3.182 5.517 6.367 11.032zm10.124-5.66L18.53 12l-6.532 11.315-1.634-2.83c2.129-3.673 4.25-7.351 6.373-11.028h3.592l3.102 5.374z", "deepseek": "M23.748 4.651c-.254-.124-.364.113-.512.233-.051.04-.094.09-.137.137-.372.397-.806.657-1.373.626-.829-.046-1.537.214-2.163.848-.133-.782-.575-1.248-1.247-1.548-.352-.155-.708-.311-.955-.65-.172-.24-.219-.509-.305-.774-.055-.16-.11-.323-.293-.35-.2-.031-.278.136-.356.276-.313.572-.434 1.202-.422 1.84.027 1.436.633 2.58 1.838 3.393.137.094.172.187.129.323-.082.28-.18.553-.266.833-.055.179-.137.218-.328.14a5.5 5.5 0 0 1-1.737-1.179c-.857-.828-1.631-1.743-2.597-2.46a12 12 0 0 0-.689-.47c-.985-.957.13-1.743.387-1.836.27-.098.094-.433-.778-.428-.872.003-1.67.295-2.687.685a3 3 0 0 1-.465.136 9.6 9.6 0 0 0-2.883-.101c-1.885.21-3.39 1.1-4.497 2.622C.082 8.776-.231 10.854.152 13.02c.403 2.284 1.568 4.175 3.36 5.653 1.857 1.533 3.997 2.284 6.438 2.14 1.482-.085 3.132-.284 4.994-1.86.47.234.962.328 1.78.398.629.058 1.235-.031 1.705-.129.735-.155.684-.836.418-.961-2.155-1.004-1.682-.595-2.112-.926 1.095-1.295 2.768-3.598 3.284-6.733.05-.346.115-.834.108-1.114-.004-.171.035-.238.23-.257a4.2 4.2 0 0 0 1.545-.475c1.397-.763 1.96-2.016 2.093-3.517.02-.23-.004-.467-.247-.588M11.58 18.168c-2.088-1.642-3.101-2.183-3.52-2.16-.39.024-.32.472-.234.763.09.288.207.487.371.74.114.167.192.416-.113.603-.673.416-1.842-.14-1.897-.168-1.361-.801-2.5-1.86-3.301-3.306-.775-1.393-1.225-2.888-1.299-4.482-.02-.385.094-.522.477-.592a4.7 4.7 0 0 1 1.53-.038c2.131.311 3.946 1.264 5.467 2.774.868.86 1.525 1.887 2.202 2.89.72 1.066 1.494 2.082 2.48 2.915.348.291.626.513.892.677-.802.09-2.14.109-3.055-.615zm1.001-6.44a.306.306 0 0 1 .415-.287.3.3 0 0 1 .113.074.3.3 0 0 1 .086.214c0 .17-.136.307-.308.307a.303.303 0 0 1-.306-.307m3.11 1.596c-.2.081-.4.151-.591.16a1.25 1.25 0 0 1-.798-.254c-.274-.23-.47-.358-.551-.758a1.7 1.7 0 0 1 .015-.588c.07-.327-.007-.537-.238-.727-.188-.156-.426-.199-.689-.199a.6.6 0 0 1-.254-.078.253.253 0 0 1-.114-.358 1 1 0 0 1 .192-.21c.356-.202.767-.136 1.146.016.352.144.618.408 1.001.782.392.451.462.576.685.915.176.264.336.536.446.848.066.194-.02.353-.25.45", "mistralai": "M17.143 3.429v3.428h-3.429v3.429h-3.428V6.857H6.857V3.43H3.43v13.714H0v3.428h10.286v-3.428H6.857v-3.429h3.429v3.429h3.429v-3.429h3.428v3.429h-3.428v3.428H24v-3.428h-3.43V3.429z", "nvidia": "M8.948 8.798v-1.43a6.7 6.7 0 0 1 .424-.018c3.922-.124 6.493 3.374 6.493 3.374s-2.774 3.851-5.75 3.851c-.398 0-.787-.062-1.158-.185v-4.346c1.528.185 1.837.857 2.747 2.385l2.04-1.714s-1.492-1.952-4-1.952a6.016 6.016 0 0 0-.796.035m0-4.735v2.138l.424-.027c5.45-.185 9.01 4.47 9.01 4.47s-4.08 4.964-8.33 4.964c-.37 0-.733-.035-1.095-.097v1.325c.3.035.61.062.91.062 3.957 0 6.82-2.023 9.593-4.408.459.371 2.34 1.263 2.73 1.652-2.633 2.208-8.772 3.984-12.253 3.984-.335 0-.653-.018-.971-.053v1.864H24V4.063zm0 10.326v1.131c-3.657-.654-4.673-4.46-4.673-4.46s1.758-1.944 4.673-2.262v1.237H8.94c-1.528-.186-2.73 1.245-2.73 1.245s.68 2.412 2.739 3.11M2.456 10.9s2.164-3.197 6.5-3.533V6.201C4.153 6.59 0 10.653 0 10.653s2.35 6.802 8.948 7.42v-1.237c-4.84-.6-6.492-5.936-6.492-5.936z", "googlegemini": "M11.04 19.32Q12 21.51 12 24q0-2.49.93-4.68.96-2.19 2.58-3.81t3.81-2.55Q21.51 12 24 12q-2.49 0-4.68-.93a12.3 12.3 0 0 1-3.81-2.58 12.3 12.3 0 0 1-2.58-3.81Q12 2.49 12 0q0 2.49-.96 4.68-.93 2.19-2.55 3.81a12.3 12.3 0 0 1-3.81 2.58Q2.49 12 0 12q2.49 0 4.68.96 2.19.93 3.81 2.55t2.55 3.81", "meta": "M6.915 4.03c-1.968 0-3.683 1.28-4.871 3.113C.704 9.208 0 11.883 0 14.449c0 .706.07 1.369.21 1.973a6.624 6.624 0 0 0 .265.86 5.297 5.297 0 0 0 .371.761c.696 1.159 1.818 1.927 3.593 1.927 1.497 0 2.633-.671 3.965-2.444.76-1.012 1.144-1.626 2.663-4.32l.756-1.339.186-.325c.061.1.121.196.183.3l2.152 3.595c.724 1.21 1.665 2.556 2.47 3.314 1.046.987 1.992 1.22 3.06 1.22 1.075 0 1.876-.355 2.455-.843a3.743 3.743 0 0 0 .81-.973c.542-.939.861-2.127.861-3.745 0-2.72-.681-5.357-2.084-7.45-1.282-1.912-2.957-2.93-4.716-2.93-1.047 0-2.088.467-3.053 1.308-.652.57-1.257 1.29-1.82 2.05-.69-.875-1.335-1.547-1.958-2.056-1.182-.966-2.315-1.303-3.454-1.303zm10.16 2.053c1.147 0 2.188.758 2.992 1.999 1.132 1.748 1.647 4.195 1.647 6.4 0 1.548-.368 2.9-1.839 2.9-.58 0-1.027-.23-1.664-1.004-.496-.601-1.343-1.878-2.832-4.358l-.617-1.028a44.908 44.908 0 0 0-1.255-1.98c.07-.109.141-.224.211-.327 1.12-1.667 2.118-2.602 3.358-2.602zm-10.201.553c1.265 0 2.058.791 2.675 1.446.307.327.737.871 1.234 1.579l-1.02 1.566c-.757 1.163-1.882 3.017-2.837 4.338-1.191 1.649-1.81 1.817-2.486 1.817-.524 0-1.038-.237-1.383-.794-.263-.426-.464-1.13-.464-2.046 0-2.221.63-4.535 1.66-6.088.454-.687.964-1.226 1.533-1.533a2.264 2.264 0 0 1 1.088-.285z", "x": "M14.234 10.162 22.977 0h-2.072l-7.591 8.824L7.251 0H.258l9.168 13.343L.258 24H2.33l8.016-9.318L16.749 24h6.993zm-2.837 3.299-.929-1.329L3.076 1.56h3.182l5.965 8.532.929 1.329 7.754 11.09h-3.182z"};
function mi(m,small,cls){m=m||"?";const p=PROV.find(([r])=>r.test(m))||[0,(m.replace(/^.*\//,"")[0]||"?").toUpperCase(),"var(--muted)"];
  const ic=p[3]&&LOGO[p[3]]?`<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#fff" d="${LOGO[p[3]]}"/></svg>`:esc(p[1]);
  return `<span class="mi${small?" s":""}${cls?" "+cls:""}" style="background:${p[2]}" title="${esc(m)}">${ic}</span>`}
/* small Markdown reader: headings, lists, tables, code, quotes, links, bold, italics */
function inl(s){return esc(s).replace(/`([^`]+)`/g,"<code>$1</code>").replace(/\*\*([^*]+)\*\*/g,"<b>$1</b>")
  .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g,"$1<i>$2</i>").replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g,'<a href="$2" target="_blank" rel="noopener">$1</a>')}
const LI=/^\s*([-*+]|\d+[.)])\s+/;
function md(src){const L=String(src||"").replace(/\r/g,"").split("\n");let h="",i=0;
  const cells=l=>l.trim().replace(/^\||\|$/g,"").split("|").map(c=>c.trim());
  while(i<L.length){const l=L[i];
    if(/^\s*```/.test(l)){const b=[];i++;while(i<L.length&&!/^\s*```/.test(L[i]))b.push(L[i++]);i++;h+=`<pre><code>${esc(b.join("\n"))}</code></pre>`;continue}
    if(/^\s*\|.*\|\s*$/.test(l)&&i+1<L.length&&/^\s*\|?\s*:?-{2,}/.test(L[i+1])){const hd=cells(l);i+=2;const rows=[];
      while(i<L.length&&/^\s*\|.*\|\s*$/.test(L[i]))rows.push(cells(L[i++]));
      h+="<table><tr>"+hd.map(c=>`<th>${inl(c)}</th>`).join("")+"</tr>"+rows.map(r=>"<tr>"+r.map(c=>`<td>${inl(c)}</td>`).join("")+"</tr>").join("")+"</table>";continue}
    const m=l.match(/^(#{1,6})\s+(.*)/);if(m){const n=Math.min(4,m[1].length);h+=`<h${n}>${inl(m[2])}</h${n}>`;i++;continue}
    if(/^\s*(-{3,}|\*{3,})\s*$/.test(l)){h+="<hr>";i++;continue}
    if(/^\s*>/.test(l)){const b=[];while(i<L.length&&/^\s*>/.test(L[i]))b.push(L[i++].replace(/^\s*>\s?/,""));h+=`<blockquote>${md(b.join("\n"))}</blockquote>`;continue}
    if(LI.test(l)){const ol=/^\s*\d/.test(l);const b=[];
      while(i<L.length&&(LI.test(L[i])||(/^\s{2,}\S/.test(L[i])&&b.length))){
        if(LI.test(L[i]))b.push(L[i].replace(LI,""));else b[b.length-1]+=" "+L[i].trim();i++}
      h+=(ol?"<ol>":"<ul>")+b.map(x=>`<li>${inl(x)}</li>`).join("")+(ol?"</ol>":"</ul>");continue}
    if(!l.trim()){i++;continue}
    const p=[];while(i<L.length&&L[i].trim()&&!/^(#{1,6}\s|\s*```|\s*>|\s*\|.*\|\s*$)/.test(L[i])&&!LI.test(L[i]))p.push(L[i++]);
    if(!p.length)p.push(L[i++]);h+=`<p>${p.map(inl).join("<br>")}</p>`}
  return h}
/* a tool call told in words */
function words(tool,args){let a={};try{a=JSON.parse(args||"{}")}catch(e){a={testo:args}}
  const c=x=>`<code>${esc(String(x??"").slice(0,140))}</code>`;
  switch(tool){
   case"read_file":return `${mico("read")} Legge ${c(a.path)}${a.start||a.offset?` dalla riga ${esc(a.start||a.offset)}`:""}${a.end?` alla ${esc(a.end)}`:""}${a.lines||a.limit?` (${esc(a.lines||a.limit)} righe)`:""}`;
   case"grep":return `${mico("search")} Cerca ${c(a.pattern)}${a.path?` in ${c(a.path)}`:""}`;
   case"list_dir":return `${mico("proj")} Guarda la cartella ${c(a.path)}`;
   case"write_file":return `${mico("write")} Scrive ${c(a.path)}${a.content?` (${String(a.content).length} caratteri)`:""}`;
   case"run":return `${mico("run")} Esegue ${c(a.cmd||a.command)}`;
   default:{const k=Object.keys(a);return `${mico("tool")} ${esc(tool)} ${k.slice(0,2).map(x=>`${esc(x)} ${c(a[x])}`).join(" ")}`}}}
const FILTERS=["tutti","in corso","in coda","fermo","fatto"];
$("filters").innerHTML=FILTERS.map(f=>`<button data-f="${f}" class="${f==filt?"on":""}">${f}</button>`).join("");
$("filters").onclick=e=>{if(!e.target.dataset.f)return;filt=e.target.dataset.f;
  [...$("filters").children].forEach(b=>b.classList.toggle("on",b.dataset.f==filt));renderList()};
document.querySelector(".tabs").onclick=e=>{if(!e.target.dataset.t)return;tab=e.target.dataset.t;
  [...document.querySelectorAll(".tabs button")].forEach(b=>b.classList.toggle("on",b.dataset.t==tab));renderSide()};
function closeDrawer(){document.body.classList.remove("drawer")}
const PRIO={2:"alta",1:"normale",0:"bassa"};
function execOptions(cur){const o=[["auto","automatico (modelli API)"]];
  Object.entries(cli).forEach(([k,v])=>{if(v.enabled&&v.path)o.push(["cli:"+k,v.label+" (abbonamento)"])});
  (conf.remote_hosts||[]).forEach(h=>Object.keys(cli).forEach(k=>o.push(["cli:"+k+"@"+h,k+" via SSH · "+h])));
  apim.forEach(m=>o.push([m,m]));if(cur&&!o.find(x=>x[0]==cur))o.push([cur,cur]);
  return o.map(([v,t])=>`<option value="${esc(v)}" ${v==cur?"selected":""}>${esc(t)}</option>`).join("")}
const __L={set innerHTML(h){const e=$("list");if(e._h!==h){e._h=h;e.innerHTML=h}}};
let sortMode=localStorage.getItem("sortMode")||"num-asc";
function collapseSide(){if(innerWidth<=1100){closeDrawer();return}document.body.classList.toggle("sidecol")}
function renderList(){
  const q=$("q").value.toLowerCase();
  const cmp={"num-asc":(a,b)=>a.num-b.num,"num-desc":(a,b)=>b.num-a.num,"end-desc":(a,b)=>((b.end||0)-(a.end||0))||a.num-b.num,"end-asc":(a,b)=>((a.end||0)-(b.end||0))||a.num-b.num,"title":(a,b)=>a.title.localeCompare(b.title)}[sortMode]||((a,b)=>a.num-b.num);
  const l=jobs.filter(j=>(filt=="tutti"||j.state==filt)&&(!q||(j.num+" "+j.title).toLowerCase().includes(q)))
    .sort((a,b)=>(sortMode==="num-asc"&&a.state=="in coda"&&b.state=="in coda"&&b.prio!=a.prio)?b.prio-a.prio:cmp(a,b));
  __L.innerHTML=l.map(j=>{const top=Object.entries(j.models).sort((a,b)=>b[1]-a[1])[0];
    const title=j.title.replace(/^Compito\s*\d+\s*[—-]\s*/,"").replace(/^\d+\s*[-–]\s*/,"");
    const pr=j.prio==2?`<span class="prioic" style="color:var(--bad)" title="priorità alta">${mico("up")}</span>`:j.prio==0?`<span class="prioic" style="color:var(--accent)" title="priorità bassa">${mico("down")}</span>`:`<span class="prioic" style="color:var(--text)" title="priorità normale">${mico("arrow")}</span>`;
    const stIc=j.state=="in corso"?``:j.state=="fatto"?(j.kind=="OK"?`<span class="prioic" style="color:var(--ok)" title="fatto e rivisto">${mico("checks")}</span>`:`<span class="prioic" style="color:var(--ok)" title="fatto">${mico("task")}</span>`):j.kind=="SCARTATO"?`<span class="prioic" style="color:var(--bad)" title="scartato">${mico("x")}</span>`:`<span class="prioic" style="color:var(--muted)" title="${esc(j.state)}">${mico("dur")}</span>`;
    const reviewDot=j.reviewing||j.kind?`<div title="${j.reviewing?"Revisione in corso":j.kind=="SCARTATO"?"Revisione respinta":"Revisione superata"}" class="dot review ${j.reviewing?"pending":j.kind=="SCARTATO"?"rejected":""}"></div>`:"";
    const repeat=j.repeated?`<span class="badge warn" title="Compito rilanciato">↻</span>`:"";
    const who=j.last_model||(String(j.exec||"").startsWith("cli:")?j.exec:"");
    const modelIcon=j.state=="in corso"&&who?mi(who,1,"run"):(top?mi(top[0],1):(who&&j.state!="in coda"?mi(who,1):""));
    return `<div class="item ${j.num==sel?"sel":""}" data-n="${j.num}"><div class="dot ${j.state.replace(" ","-")}"></div>${reviewDot}
    <div class="tw"><div class="t">${j.num} · ${esc(title)}</div>
    <div class="m">${pr}${stIc}${repeat}${modelIcon}<span>${ago(j.end)}</span></div></div></div>`}).join("")
    ||`<div class="m" style="padding:12px">Nessun compito</div>`;
}
function showList(){document.body.classList.remove("pick");$("nav-title").textContent=conf.title||"Agent Dashboard";if(phone())window.scrollTo(0,0)}
async function killTask(n){if(!confirm("Terminare il compito "+n+" e CANCELLARLO? Il file del compito viene spostato in trash/."))return;const r=await post("api/kill",{num:n});toast(r.d.result||r.d.error||"fatto");await loadJobs()}
$("list").onclick=e=>{const it=e.target.closest(".item");if(!it)return;sel=+it.dataset.n;jump=true;det=null;
  toggleAna(false);document.body.classList.add("pick");if(phone())window.scrollTo(0,0);renderList();loadDetail()};
function badge(s){const c=s=="fatto"?"ok":s=="fermo"?"bad":s=="in corso"?"warn":"";return `<span class="badge ${c}">${s}</span>`}
function effortSupport(){const he=$("he"),hf=$("hf");if(!he||!hf)return;const model=he.value;for(const o of hf.options){const supported=!o.value||model==="cli:claude"||model==="cli:codex"&&["low","medium","high"].includes(o.value)||(!model.startsWith("cli:")&&model!=="auto"&&/(gpt|o1|o3|o4|reasoning)/i.test(model)&&["low","medium","high"].includes(o.value));o.disabled=!supported}if(hf.selectedOptions[0]?.disabled)hf.value=""}
async function saveExec(num){effortSupport();const r=await post("api/task",{num,exec:$("he").value,effort:$("hf").value});toast(r.ok?"Modello e impegno salvati":r.d.error)}
function renderHead(){const s=det.summary;
  $("nav-title").textContent=s.title;
  $("drawer-title").textContent=`Task #${s.num}`;
  const mini=`${badge(s.state)}${s.verdict?`<span class="badge ${s.kind=="SCARTATO"?"bad":s.kind?"ok":""}">${esc(s.verdict.replace("VERDETTO: ",""))}</span>`:""}${s.wait&&s.wait.until?`<span class="badge warn" title="in attesa del rate limit">${mico("dur")} ${esc(s.wait.model)} ~${new Date(s.wait.until*1000).toLocaleTimeString("it",{hour:"2-digit",minute:"2-digit"})}</span>`:""}${s.parked?`<span class="badge bad">parkata dal watchdog</span>`:""}${s.stale?`<span class="badge bad">ferma ${Math.max(1,Math.round((Date.now()/1000-(s.end||0))/60))} min · ${fmt(s.tpm_task||0)} tok/min</span>`:""}`;
  $("head").innerHTML=`<h2>${esc(s.title)}</h2><div class="mini-chips">${mini}</div>`}
function renderConv(){
  const c=$("conv");const atBottom=c.scrollHeight-c.scrollTop-c.clientHeight<80;
  const open=new Set([...c.querySelectorAll("details[open]")].map(d=>d.dataset.k));
  let h=`<div class="msg"><div class="who">${mico("task")} compito</div><div class="bubble task md">${md((det.text||"").replace(/^[ \t]*#[^\n]*\n+/, ""))}</div></div>`;
  const lastReal=det.events.reduce((a,x,i)=>(x.msg||x.tool||x.review)?i:a,-1);
  det.events.forEach((e,i)=>{
    const rv=e.review?" review":"";
    if(e.stream){if(i>lastReal){const m=e.model||"modello";h+=`<div class="msg"><div class="who">${mi(m)}<span>${esc(m)} · scrive…</span></div><div class="bubble md run">${md(e.stream)}</div></div>`}return}
    if(e.msg){const m=e.picked||e.model||"modello";const lv=classifyLog(e);const bc=lv=="ERROR"?" err":lv=="WARN"?" warn":"";
      const who=`${mi(m)}<span>${esc(m)}${e.usage?` · ${fmt(e.usage.total_tokens)} token`:""}${e.t?` · ${new Date(e.t*1000).toLocaleTimeString("it")}`:""}${e.review?" · revisione":""}</span>`;
      const txt=(e.msg.content||"").trim();
      if(txt)h+=`<div class="msg"><div class="who">${who}</div><div class="bubble md${rv}${bc}">${md(txt)}</div></div>`;
      else h+=`<div class="msg" style="margin-bottom:4px"><div class="who">${who}</div></div>`;}
    else if(e.tool){const tc=classifyLog(e)=="ERROR"?" err":"";const run=i===det.events.length-1?" run":"";h+=`<div class="who toolrow${tc}${run}" onclick="const d=this.nextElementSibling;d.open=!d.open">${mico("tool")}<span class="tt">${words(e.tool,e.args)}</span>${e.usage?`<span class="ttok"> · ${fmt(e.usage.total_tokens)} tok</span>`:""}${e.t?`<span class="ttok"> · ${new Date(e.t*1000).toLocaleTimeString("it")}</span>`:""}${e.review?`<span class="ttok"> · revisione</span>`:""}</div><details data-k="${i}" ${open.has(String(i))?"open":""}><summary style="display:none">tool</summary><pre style="max-width:860px;margin:0 auto 6px">${esc(e.result)}</pre></details>`}
    else if(e.nudge){const nn=String(e.nudge);const lv=/error|errore|fail|exception|scartato|troppi errori/i.test(nn)?"err":/warn|attenzione/i.test(nn)?"warn":"";h+=`<div class="who ${lv}" style="max-width:860px;margin:0 auto 2px">${mico("log")} runner: ${esc(nn)}</div>`}
    else if(e.step==="cd"){const ts=e.t?` · ${new Date(e.t*1000).toLocaleTimeString("it")}`:"";h+=`<div class="who warn" style="max-width:860px;margin:0 auto 2px">${mico("dur")} api wait: modelli in cooldown/occupati, riprovo tra ${esc(e.wait??"?")}s${ts}</div>`}
    else if(e.step==="fallback"){const ts=e.t?` · ${new Date(e.t*1000).toLocaleTimeString("it")}`:"";const wd=e.workdir?` · workdir ${esc(e.workdir)}`:"";h+=`<div class="who err" style="max-width:860px;margin:0 auto 2px">${mico("log")} runner: troppi cooldown API (${esc(e.cooldowns??"?")}): il compito passa a ${esc(e.to??"—")}${wd}${ts}</div>`}
  });
  const cdN=det.events.filter(e=>e.step==="cd").length;   // rendered inline above, with their timestamp
  {const rows=String(det.out||"").split(/\r?\n/).filter(Boolean).filter(t=>!(cdN&&t.includes("api wait: modelli in cooldown")));
   /* a CLI worker (Vibe...) streams its steps as "[task] text": drop the repeated prefix and the noise, keep only the latest heartbeat */
   const BEAT=/^(\[[^\]]+\]\s*)?vivo da \d+ min/;let lastBeat=-1;rows.forEach((t,i)=>{if(BEAT.test(t))lastBeat=i});
   const running=(det.summary||{}).state=="in corso";const out=[];let lastVibe=false;
   const vm=(txt,think)=>{const hd=lastVibe?"":`<div class="who">${mi("cli:vibe")}<span>Vibe${think?" · ragiona":""}</span></div>`;lastVibe=true;
     return `<div class="msg" style="margin-bottom:6px">${hd}<div class="bubble md${think?" think":""}">${md(txt)}</div></div>`};
   rows.forEach((t,i)=>{const raw=t.replace(/^\[[^\]]+\]\s*/,"");
    if(/^callback$/i.test(raw)||/^Reading API keys from the system keyring/.test(raw)||(BEAT.test(t)&&i!==lastBeat))return;
    let m;
    if((m=raw.match(/^risposta:\s*([\s\S]*)$/))){out.push(vm(m[1],false));return}
    if((m=raw.match(/^pensa:\s*([\s\S]*)$/))){out.push(vm(m[1],true));return}
    let ic="log",lv="",body=raw,tag="";
    if(BEAT.test(t)){ic="beat"}
    else if((m=raw.match(/^([\s\S]*?)\s*\[(completed|failed|running|cancelled|skipped|pending)\]\s*$/))){body=m[1];
      ic=/^(bash|Running|Starting|run)\b/i.test(body)?"run":/^(Read|Reading)\b/i.test(body)?"read":/^(Writ|Edit|Creat)/i.test(body)?"write":/^(Search|grep|glob|find)/i.test(body)?"search":"tool";
      if(m[2]=="failed"){lv="err";tag="errore"}else if(m[2]=="completed")tag="ok";else tag=m[2]}
    else lv=/error|exception|failed|429|50[234]|timeout|troppi errori/i.test(raw)?"err":/warn/i.test(raw)?"warn":"";
    lastVibe=false;out.push(`<div class="who logrow ${lv}" title="${esc(raw)}" onclick="this.classList.toggle('open')">${mico(ic)} <span class="tt">${esc(body)}</span>${tag?`<span class="ttok">${tag}</span>`:""}</div>`)});
   if(running&&out.length&&out[out.length-1].startsWith('<div class="who logrow'))out[out.length-1]=out[out.length-1].replace('class="who logrow','class="who logrow run');
   h+=out.join("")}
  if(c._h===h)return;c._h=h;c.innerHTML=h;if(!phone()&&(jump||atBottom)){c.scrollTop=c.scrollHeight}jump=false;
}
function renderSide(){
  if(!det){$("side").innerHTML="";return}const s=det.summary;let h="";
  if(tab=="info"){h=`<details class="setsec" open><summary>Dettagli e impostazioni</summary>
    <div class="metachips"><span class="chip" title="passi">${mico("steps")} <b>${s.steps}</b></span><span class="chip" title="token">${mico("token")} <b>${fmt(s.tokens)}</b></span><span class="chip" title="durata">${mico("dur")} ${dur(s.start,s.end)}</span><span class="chip" title="ultimo passo">${mico("last")} ${ago(s.end)}</span>${det.project?`<span class="chip">${esc(det.project.name)} · ${esc(det.project.git.provider||'Git')} ${det.project.git.sync?.ahead===null?'n/d':!det.project.git.sync?.ahead&&!det.project.git.sync?.behind?'aggiornato':`↑${det.project.git.sync?.ahead||0}/↓${det.project.git.sync?.behind||0}`}</span>`:''}</div>
    <div class="metachips"><label class="chip" title="priorità">${mico("prio")} <select id="hp">${[2,1,0].map(p=>`<option value="${p}" ${p==s.prio?"selected":""}>${PRIO[p]}</option>`).join("")}</select></label>
    <label class="chip" title="esecutore">${mico("model")} <select id="he">${execOptions(s.exec)}</select></label>
    <label class="chip" title="impegno">${mico("effort")} <select id="hf">${["","low","medium","high","xhigh","max"].map(x=>`<option value="${x}" ${x===s.effort?"selected":""}>${x||"predefinito"}</option>`).join("")}</select></label></div>
    <div class="metachips" style="margin-top:8px">${s.state!="in corso"?`<button class="btn btn-secondary" id="hr" title="Rilancia il compito, anche con un altro modello o più passi">↻ Riprova</button>`:`<button class="btn btn-secondary" id="fr" title="Termina il processo del compito e lo rimette in coda">⏻ Riavvia</button>`}<button class="btn btn-secondary" id="kx" title="Termina il processo (se vivo) e cancella il compito (va in trash/)">✕ Termina</button></div></details>
    ${det.project?`<div class="project-meta">📦 ${esc(det.project.name)} · ${projectSync(det.project.git)}</div>`:""}<div class="stats"><div class="stat"><b>${s.state}</b><span>stato</span></div>
    <div class="stat"><b>${s.steps}</b><span>passi</span></div><div class="stat"><b>${fmt(s.tokens)}</b><span>token</span></div>
    <div class="stat"><b>${dur(s.start,s.end)}</b><span>durata</span></div></div>
    <h4>Modelli</h4>${Object.entries(s.models).sort((a,b)=>b[1]-a[1]).map(([m,n])=>`<div style="display:flex;gap:6px;align-items:center;margin:3px 0">${mi(m,1)}${esc(m)} <span style="color:var(--muted)">× ${n}</span></div>`).join("")||"—"}
    <h4>Inizio / fine</h4><div>${s.start?new Date(s.start*1000).toLocaleString("it"):"—"}<br>${s.end?new Date(s.end*1000).toLocaleString("it"):"—"}</div>
    <h4>Descrizione</h4><div class="md">${md(det.text)}</div>`}
  else if(tab=="rep"){h=det.reports.map(r=>`<h4>${esc(r.path)} ${r.discarded?'<span class="badge bad">scartato</span>':r.exists?'<span class="badge ok">presente</span>':'<span class="badge">mancante</span>'}</h4><div class="md">${r.text?md(r.text):"(vuoto)"}</div>`).join("<hr>")||"Nessun report atteso"}
  else if(tab=="rev"){const r=det.review;h=r.verdict?`<h4>${esc(r.verdict)}</h4><div class="md">${r.text?md(r.text.split("\n").slice(1).join("\n")):"Revisione passata al giudice: la fa al prossimo controllo."}</div>`:"Nessuna revisione (i compiti prima della revisione automatica non ne hanno)."}
  else{renderLogs();return}
  $("side").innerHTML=h;
  if(tab=="info"){const hp=$("hp"),he=$("he"),hf=$("hf"),s2=det.summary;
    if(hp)hp.onchange=async e=>{const r=await post("api/task",{num:s2.num,prio:+e.target.value});toast(r.ok?"Priorità salvata":r.d.error);loadJobs()};
    if(he)he.onchange=()=>saveExec(s2.num);
    if(hf)hf.onchange=()=>saveExec(s2.num);
    effortSupport();
    if($("hr"))$("hr").onclick=()=>openRetry(s2);
    if($("fr"))$("fr").onclick=async()=>{if(!confirm("Terminare il compito "+s2.num+" e rimetterlo in coda?"))return;const r=await post("api/forcerestart",{num:s2.num});toast(r.d.result||"fatto");await loadJobs()};
    if($("kx"))$("kx").onclick=()=>killTask(s2.num)}
}
function openDrawer(){if(phone()){document.body.classList.add("drawer");if(tab=="out")loadLogs()}}
function classifyLog(e){const raw=JSON.stringify(e);const level=String(e.level||e.type||e.tool||"").toUpperCase();
  if(/ERROR|EXCEPTION|FAIL|SCARTATO/.test(level+" "+raw))return"ERROR";
  if(/WARN/.test(level))return"WARN";if(e.tool)return"TOOL";if(e.review)return"SYSTEM";
  if(e.msg)return"INFO";return"DEBUG"}
function logLines(){const es=(logData&&logData.events)||[];const out=[];
 es.forEach(e=>{const lvl=classifyLog(e),stamp=e.t?new Date(e.t*1000).toLocaleString("it"):"";
   const body=e.msg?(typeof e.msg.content=="string"?e.msg.content:JSON.stringify(e.msg.content)):e.tool?`${e.tool} ${e.args||""} → ${e.result||""}`:e.nudge?`runner: ${e.nudge}`:e.step==="cd"?`api wait: cooldown, riprovo tra ~${e.wait}s`:e.step==="fallback"?`fallback API→CLI → ${e.to} dopo ${e.cooldowns} cooldown`:JSON.stringify(e);
   out.push({lvl,text:`${stamp}${stamp?" ":""}[${lvl}] ${body}`})});
 String(logData?.out||"").split(/\r?\n/).filter(Boolean).forEach(text=>out.push({lvl:/error|exception|failed/i.test(text)?"ERROR":"INFO",text}));return out}
async function loadLogs(){if(!det)return;const n=det.summary.num;if(logTask!==n){logData=null;logTask=n}
 try{logData=await fetch(`api/job/${n}/logs`).then(r=>r.json())}catch(e){logData={events:[],out:"Impossibile caricare i log"}}
 if(det&&det.summary.num===n&&tab=="out")renderLogs()}
function renderLogs(){if(!det)return;const n=det.summary.num;
 if(logTask!==n){logData=null;logTask=n}
 if(!logData){$("side").innerHTML='<div class="logtools">Caricamento log…</div>';loadLogs();return}
 const lvls=["TUTTI","INFO","DEBUG","WARN","ERROR","TOOL","SYSTEM"];
 if(!$("logview")){
  $("side").innerHTML=`<div class="logtools"><input id="log-search" placeholder="Cerca nei log…"><select id="log-level">${lvls.map(x=>`<option>${x}</option>`).join("")}</select><button id="log-copy">Copia</button><button id="log-download">Scarica</button><label><input type="checkbox" id="log-wrap" ${logWrap?"checked":""}> wrap</label><label><input type="checkbox" id="log-auto" ${logAuto?"checked":""}> auto</label></div><div id="logview"><div class="logspacer"></div><div class="logrows"></div></div>`;
  $("log-search").oninput=()=>renderLogs();$("log-level").onchange=()=>renderLogs();
  $("log-wrap").onchange=e=>{logWrap=e.target.checked;$("logview").style.whiteSpace=logWrap?"pre-wrap":"pre"};
  $("log-auto").onchange=e=>{logAuto=e.target.checked};
  $("log-copy").onclick=()=>navigator.clipboard?.writeText(currentLogRows.map(x=>x.text).join("\n"));
  $("log-download").onclick=()=>{const a=document.createElement("a"),url=URL.createObjectURL(new Blob([currentLogRows.map(x=>x.text).join("\n")],{type:"text/plain"}));a.href=url;a.download=`task-${n}.log`;a.click();URL.revokeObjectURL(url)};
 }
 const view=$("logview"),search=$("log-search"),level=$("log-level"),focused=document.activeElement===search,selection=focused?search.selectionStart:null;
 const oldTop=view.scrollTop,wasBottom=view.scrollHeight-view.scrollTop-view.clientHeight<30;
 const q=search.value,lvl=level.value,all=logLines(),rows=all.filter(x=>(lvl=="TUTTI"||x.lvl==lvl)&&(!q||x.text.toLowerCase().includes(q.toLowerCase())));
 currentLogRows=rows;const sp=view.querySelector(".logspacer"),layer=view.querySelector(".logrows"),rowH=20,win=Math.ceil(view.clientHeight/rowH)+10;
 function paint(){const start=Math.max(0,Math.floor(view.scrollTop/rowH)-5),end=Math.min(rows.length,start+win);sp.style.height=(rows.length*rowH)+"px";layer.style.transform=`translateY(${start*rowH}px)`;layer.innerHTML=rows.slice(start,end).map(x=>`<div class="logrow ${x.lvl=="ERROR"?"error":x.lvl=="WARN"?"warn":(x.lvl=="INFO"||x.lvl=="DEBUG")?"info":""}" style="height:${rowH}px">${esc(x.text)}</div>`).join("")}
 view.style.whiteSpace=logWrap?"pre-wrap":"pre";view.onscroll=paint;
 if(logAuto&&wasBottom)view.scrollTop=view.scrollHeight;else view.scrollTop=oldTop;paint();
 if(focused){search.focus();search.setSelectionRange(selection,selection)}
}
let currentLogRows=[];
/* analytics */
function bar(v,max,col){return `<div class="barw"><div class="bar" style="width:${max?Math.max(2,100*v/max):0}%;${col?"background:"+col:""}"></div></div>`}
let anaData=null;
async function loadAna(){try{const [a,g]=await Promise.all([fetch("api/analytics").then(r=>r.json()),fetch("api/git").then(r=>r.json())]);anaData=[a,g];renderAna()}catch(e){$("ana").innerHTML="Analytics non disponibili"}}
function renderAna(){if(!anaData)return;const [a,g]=anaData,M=a.models;
  const tot=M.reduce((s,m)=>s+m.tokens,0),steps=M.reduce((s,m)=>s+m.steps,0);
  const best=M.find(m=>m.quality!=null&&m.judged>=2)||M.find(m=>m.quality!=null);
  const key={quality:m=>m.quality??-1,tokens:m=>m.tokens,steps:m=>m.steps,tasks:m=>m.tasks,tok_per_step:m=>-m.tok_per_step,
    scart:m=>-(m.SCARTATO/((m.OK+m.CORRETTO+m.SCARTATO)||1))}[anaSort];
  const rows=[...M].sort((x,y)=>key(y)-key(x));
  const mt=Math.max(...M.map(m=>m.tokens),1),ms=Math.max(...M.map(m=>m.steps),1);
  const days=a.days,md2=Math.max(...days.map(d=>d[1]),1);
  const th=(k,t)=>`<th data-s="${k}" class="${anaSort==k?"on":""}">${t}${anaSort==k?" ▾":""}</th>`;
  let h=`<button class="btn btn-secondary back" onclick="toggleAna(false)">← Compiti</button><h2 style="margin-top:0">Analytics dei modelli</h2>
  <div class="cards"><div class="card"><b>${M.length}</b><span>modelli usati</span></div><div class="card"><b>${fmt(tot)}</b><span>token in tutto</span></div>
  <div class="card"><b>${fmt(steps)}</b><span>passi</span></div><div class="card"><b>${jobs.length}</b><span>compiti</span></div>
  <div class="card"><b>${best?mi(best.model,1)+esc(best.model.replace(/^.*\//,"").slice(0,16)):"—"}</b><span>migliore per qualità</span></div></div>
  <h3>Classifica</h3><div style="overflow-x:auto"><table class="rank"><tr>
  <th>#</th><th>modello</th>${th("quality","qualità")}${th("tasks","compiti")}${th("steps","passi")}${th("tokens","token")}${th("tok_per_step","token/passo")}${th("scart","OK / corr. / scart.")}</tr>`;
  rows.forEach((m,i)=>{const q=m.quality==null?"—":Math.round(m.quality*100)+"%";
    const qc=m.quality==null?"":m.quality>=.7?"var(--ok)":m.quality>=.4?"var(--warn)":"var(--bad)";
    h+=`<tr><td>${i+1}</td><td><span style="display:inline-flex;gap:6px;align-items:center">${mi(m.model)}${esc(m.model)}</span></td>
    <td style="min-width:120px"><b style="color:${qc}">${q}</b>${m.quality==null?"":bar(m.quality,1,qc)}<small style="color:var(--muted)">${m.judged?`${m.judged} giudicati`:"mai giudicato"}</small></td>
    <td>${m.tasks}</td><td style="min-width:90px">${m.steps}${bar(m.steps,ms)}</td><td style="min-width:90px">${fmt(m.tokens)}${bar(m.tokens,mt,"var(--accent-hover)")}</td>
    <td>${fmt(m.tok_per_step)}</td><td style="white-space:nowrap"><span style="color:var(--ok)">${m.OK}</span> / <span style="color:var(--warn)">${m.CORRETTO}</span> / <span style="color:var(--bad)">${m.SCARTATO}</span></td></tr>`});
  h+=`</table></div><div class="hint" style="margin:0 0 18px;max-width:none">Qualità = media dei verdetti delle revisioni (OK 100%, corretto 60%, scartato 0%), divisa tra i modelli di ogni compito in base ai passi fatti. Tocca le colonne per ordinare.</div>
  <h3>Token per giorno</h3><div class="chart">${days.map(d=>`<div style="height:${100*d[1]/md2}%"><span>${fmt(d[1])}</span></div>`).join("")}</div>
  <div class="xl">${days.map(d=>`<span>${d[0].slice(5)}</span>`).join("")}</div>`;
  if(g.repo){h+=`<h3>Progetto: ${esc(g.name)}</h3><div class="git"><div>ramo <code>${esc(g.branch||"?")}</code> · ${g.commits} commit · ${g.dirty?`<span style="color:var(--warn)">${g.dirty} file modificati</span>`:"pulito"}${g.remote?` · ${esc(g.remote)}`:""}</div>
    <ul>${g.log.map(c=>`<li><code>${esc(c.hash)}</code> ${esc(c.subject)} <span style="color:var(--muted)">· ${esc(c.author)} · ${ago(c.t)}</span></li>`).join("")}</ul></div>`}
  else h+=`<h3>Progetto</h3><div style="color:var(--muted)">${esc(g.dir)}: non è un repository git</div>`;
  $("ana").innerHTML=h;
  $("ana").querySelectorAll("th[data-s]").forEach(t=>t.onclick=()=>{anaSort=t.dataset.s;renderAna()})}
function toggleAna(on){document.body.classList.toggle("ana",on);if(on)document.body.classList.remove("projects","pick");if($("anab"))$("anab").classList.toggle("on",on);if(on){loadAna();if(phone())window.scrollTo(0,0)}}
if($("anab"))$("anab").onclick=()=>toggleAna(!document.body.classList.contains("ana"));
/* settings */
function applyConf(){document.documentElement.dataset.theme=conf.theme||"dark";$("nav-title").textContent=conf.title||"Agent Dashboard";document.title="Progetti · "+(conf.title||"Agent Dashboard");$("home-title").textContent="Progetti";clearInterval(timer);timer=setInterval(()=>{loadJobs();loadDetail()},1000*(conf.refresh_s||3))}
async function loadConf(){try{const d=await fetch("api/settings").then(r=>r.json());conf=d.settings;cli=d.cli;apim=d.models;modelInventory=(await fetch("api/models").then(r=>r.json())).models||[];
  $("s_keyhint").textContent=d.key.available?(d.key.hint?`(attuale ${d.key.hint})`:"(nessuna)"):"(keyring non disponibile)";
  applyConf();const g=d.git;$("proj").innerHTML=g.repo?`${esc(g.name)} · <code>${esc(g.branch||"")}</code> · ${g.dirty?g.dirty+" modificati":"pulito"}${projectSync(g)}`:"";}catch(e){applyConf()}}
let mpOnly=true,mpSearch="";
function renderModelPriority(){const all=[...apim,...Object.keys(cli).map(k=>"cli:"+k)];const base=conf.model_priority||[];const order=[...base,...all.filter(x=>!base.includes(x))];const box=$("model-priority");
 if(!$("mp-controls")){const c=document.createElement("div");c.id="mp-controls";c.style.cssText="display:flex;gap:.6rem;align-items:center;flex-wrap:wrap;margin:.2rem 0";c.innerHTML=`<label><input type="checkbox" id="mp-only" checked> solo disponibili</label><input id="mp-search" placeholder="Cerca modello…" style="flex:1;min-width:8rem">`;box.parentNode.insertBefore(c,box);$("mp-only").onchange=e=>{mpOnly=e.target.checked;renderModelPriority()};$("mp-search").oninput=e=>{mpSearch=e.target.value;renderModelPriority()}}
 const badge=st=>st==="disponibile"?'<span class="badge ok">disponibile</span>':(st==="esclusa"||st==="chat")?`<span class="badge warn">${esc(st)}</span>`:`<span class="badge bad">${esc(st||"n/d")}</span>`;const s=mpSearch.toLowerCase();
 box.innerHTML=order.filter((m,)=>{const inv=modelInventory.find(x=>x.id===m)||{};const st=inv.state||"";if(mpOnly&&inv.kind==="API"&&st!=="disponibile"&&st!=="chat")return false;return !s||m.toLowerCase().includes(s)}).map(m=>{const inv=modelInventory.find(x=>x.id===m)||{};return `<div draggable="true" data-model="${esc(m)}" class="project-card">↕ ${mi(m,1)} ${esc(m.startsWith("cli:")?(cli[m.slice(4)]||{}).label||m:m)} ${badge(inv.state)} <small>${esc(order.indexOf(m)+1)} · ${esc(inv.reason||"stato non verificato")}${inv.used?" · "+esc(String(inv.used))+" token":""}</small></div>`}).join("");
 let drag=null;box.querySelectorAll("[data-model]").forEach(el=>{el.ondragstart=()=>{drag=el;el.style.opacity=".45"};el.ondragend=()=>{el.style.opacity="1"};el.ondragover=e=>e.preventDefault();el.ondrop=e=>{e.preventDefault();if(drag&&drag!==el)box.insertBefore(drag,el)}})}
function openSettingsDialog(){$("s_title").value=conf.title||"";$("s_refresh").value=conf.refresh_s||3;$("s_theme").value=conf.theme||"dark";$("s_wd").value=conf.workdir||"";$("s_par").value=conf.parallel||3;const tm=conf.team||{frontier:1,large:2,small:1};$("s_tf").value=tm.frontier??1;$("s_tl").value=tm.large??2;$("s_ts").value=tm.small??1;$("s_tiers").value=Object.entries(conf.model_tiers||{}).map(([m,t])=>m+" = "+t).join("\n");$("s_fb").value=(conf.fallback||["cli:codex","cli:claude"]).join(", ");$("s_roots").value=(conf.project_roots||[]).join("\n");$("s_pinned").value=(conf.pinned_projects||[]).map(x=>x.name+" | "+x.path).join("\n");$("s_work_roots").value=(conf.work_roots||[]).join("\n");$("s_depth").value=conf.project_depth||5;$("s_freellm").value=conf.freellm_endpoint||"";$("s_forgejo").value=conf.forgejo_url||"";$("s_remote_hosts").value=(conf.remote_hosts||[]).join(", ");renderModelPriority();$("s_excludes").value=(conf.project_excludes||[]).join(", ");$("s_claude_send").checked=!!conf.claude_send_enabled;$("s_judge_cli").checked=!!conf.judge_cli_enabled;
  const opts=[["","nessuno (la revisione aspetta il prossimo controllo)"]];Object.entries(cli).forEach(([k,v])=>opts.push(["cli:"+k,v.label+(v.path?"":" — non installata")]));apim.forEach(m=>opts.push([m,m]));
  $("s_judge").innerHTML=opts.map(([v,t])=>`<option value="${esc(v)}" ${v==(conf.judge||"")?"selected":""}>${esc(t)}</option>`).join("");
  $("s_cli").innerHTML=Object.entries(cli).map(([k,v])=>`<div class="clirow">${mi(k)}<div class="ci">${esc(v.label)}<small>${v.path?esc(v.path)+(v.version?" · "+esc(v.version):""):"non trovata nel PATH"}</small></div>
    <input type="text" data-cmd="${k}" value="${esc(v.cmd)}" title="comando"><label>token <input type="number" data-cap-token="${k}" value="${(conf.cli_limits||{})[k]?.tokens||0}" min="0"></label><label>% del tetto token <input type="number" data-cap-percent="${k}" value="${(conf.cli_limits||{})[k]?.percent||0}" min="0" max="100"></label><label><input type="checkbox" data-en="${k}" ${v.enabled?"checked":""}>attiva</label></div>`).join("");
  $("s_key").value="";const af=conf.api_fallback||{};$("s_af_en").checked=af.enabled??true;$("s_af_cd").value=af.cooldowns??8;$("s_af_wd").value=conf.cli_fallback_workdir||"";renderApiFallback();renderSettingsQuota();renderRouterTests();renderCliLive();$("sdlg").showModal()}
async function renderSettingsQuota(){const box=$("s_quota");const names={codex:"Codex",claude:"Claude",gemini:"Gemini",vibe:"Mistral Vibe"};let d={};for(let i=0;i<3&&!(d&&Object.keys(d).length);i++){try{d=await fetch("/api/quota").then(r=>r.json())}catch(e){d={}}if(!(d&&Object.keys(d).length))await new Promise(r=>setTimeout(r,2500))}
 const rows=Object.entries(d||{}).map(([k,v])=>{const ws=(v.windows||[]).map(w=>`<div class="qwin"><span>${esc(w.label)}</span><div class="qbar"><i style="width:${Math.min(100,+w.pct||0)}%"></i></div><b>${+w.pct||0}%</b><small>${esc(w.resets||"")}</small></div>`).join("");return `<div class="qcard"><b>${names[k]||esc(k)}</b><small>${esc(v.plan||"")}</small>${ws||'<small>quota non ancora disponibile</small>'}</div>`});box.innerHTML=rows.join("")||'<span class="hint">Nessuna quota: serve codexbar sul client (letto via router) o un dump per vibe (~/.config/vibe/quota.json).</span>'}
function renderRouterTests(){const box=$("router-tests");const hosts=($("s_remote_hosts").value||"").split(",").map(x=>x.trim()).filter(Boolean);box.innerHTML=hosts.map(h=>`<button type="button" class="btn" data-rtest="${esc(h)}">${mico("run")} Test ${esc(h)}</button>`).join("")||'<span class="hint">Nessun alias configurato</span>';box.querySelectorAll("[data-rtest]").forEach(b=>b.onclick=async()=>{b.innerHTML=mico("dur")+" test…";const r=await post("api/router-test",{host:b.dataset.rtest});const st=$("router-status");if(r.ok&&r.d.ok){b.innerHTML=mico("task")+` ${esc(b.dataset.rtest)} · ${esc(r.d.worker)}`;st.textContent=`${b.dataset.rtest}: worker attivo (${r.d.worker})`}else{b.innerHTML=mico("x")+` ${esc(b.dataset.rtest)}`;st.textContent=`${b.dataset.rtest}: ${r.d.error||"non raggiungibile"}`}})}
function renderApiFallback(){const box=$("api-fb-order");if(!box)return;const all=Object.keys(cli).map(k=>"cli:"+k);const base=((conf.api_fallback||{}).order)||["cli:vibe","cli:codex","cli:claude"];const order=[...base,...all.filter(x=>!base.includes(x))];box.innerHTML=order.map(m=>`<div draggable="true" data-afb="${esc(m)}" class="project-card">↕ ${mi(m,1)} ${esc(m.slice(4))} <small>${esc(order.indexOf(m)+1)}</small></div>`).join("");let drag=null;box.querySelectorAll("[data-afb]").forEach(el=>{el.ondragstart=()=>{drag=el;el.style.opacity=".45"};el.ondragend=()=>{el.style.opacity="1"};el.ondragover=e=>e.preventDefault();el.ondrop=e=>{e.preventDefault();if(drag&&drag!==el)box.insertBefore(drag,el)}})}
async function renderCliLive(){const box=$("s_cli_live");if(!box)return;box.innerHTML='<span class="hint">Carico lo stato dei client CLI…</span>';let d=null;for(let i=0;i<3&&!(d&&d.clients);i++){try{d=await fetch("/api/cli-clients").then(r=>r.json())}catch(e){await new Promise(r=>setTimeout(r,2500))}}
 if(!d||!d.clients){box.innerHTML='<span class="hint">Stato dei client non ancora disponibile: riapri le impostazioni tra qualche secondo.</span>';return}
 box.innerHTML=Object.entries(d.clients).map(([k,c])=>{const locs=(c.locations||[]).map(l=>{if(l.where==="ssh"){return `<span class="badge ${l.reachable?'ok':'bad'}" title="via SSH">SSH ${esc(l.host)}${l.remote_host?" · "+esc(l.remote_host):""}${l.user?" · "+esc(l.user):""}</span> ${l.path?esc(l.version||"installata"):"non installata sul client"}${l.reachable?` · sessioni attive: ${l.sessions}`:" · non raggiungibile"}`}
   return `<span class="badge ${l.path?'ok':'warn'}" title="nel container">locale</span> ${l.path?esc(l.version||l.path):"non trovata nel PATH del container"}`}).join("<br>");
  const q=c.quota;const qtxt=q&&q.windows&&q.windows.length?q.windows.map(w=>`${esc(w.label)} ${w.pct}%`).join(" · "):"quota n/d";
  const lim=c.limited_until?` · <span class="badge bad">al limite fino a ${new Date(c.limited_until*1000).toLocaleTimeString("it",{hour:"2-digit",minute:"2-digit"})}</span>`:"";
  const run=c.running&&c.running.length?` · <span class="badge warn">compiti in corso: ${c.running.map(esc).join(", ")}</span>`:"";
  const vib=k==="vibe"?` · fonte quota vibe: ${c.vibe_quota_file?"file ~/.config/vibe/quota.json presente":"assente"}`:"";
  return `<div class="clirow">${mi(k)}<div class="ci"><b>${esc(c.label)}</b><small>${locs}<br>account/piano: ${esc(c.account||"n/d")} · quota: ${qtxt}${lim}${run}${vib}<br>token dalla coda: ${c.has_usage?fmt(c.tokens)+" totali · "+fmt(c.tok_min)+"/min":"n/d"}</small></div></div>`}).join("")||'<span class="hint">Nessun client CLI configurato</span>';
 if(!(d.hosts&&d.hosts.length))box.innerHTML+='<div class="hint">Nessun host SSH configurato in "Router — CLI sui client": i client vengono cercati solo in locale. Aggiungi un alias SSH per vedere i client sulla macchina remota.</div>';}
$("freellm-test").onclick=async()=>{const saved=await post("api/settings",{freellm_endpoint:$("s_freellm").value});if(!saved.ok){toast(saved.d.error);return}const r=await post("api/settings/freellm/test",{});$("freellm-status").textContent=`Fonte: ${r.d.source} · aggiornato: ${r.d.updated?new Date(r.d.updated*1000).toLocaleString("it"):"n/d"} · usage: ${JSON.stringify(r.d.usage)} · benchmark (${r.d.benchmark_source||"n/d"}): ${typeof r.d.benchmark==="string"?r.d.benchmark:JSON.stringify(r.d.benchmark)}`};
$("fs").onsubmit=async e=>{if(e.submitter&&e.submitter.value!="ok")return;e.preventDefault();
  const c={};document.querySelectorAll("[data-en]").forEach(x=>{c[x.dataset.en]=Object.assign(c[x.dataset.en]||{},{enabled:x.checked})});
  document.querySelectorAll("[data-cmd]").forEach(x=>{c[x.dataset.cmd]=Object.assign(c[x.dataset.cmd]||{},{cmd:x.value})});
  const cli_limits={};document.querySelectorAll("[data-cap-token]").forEach(x=>cli_limits[x.dataset.capToken]=Object.assign(cli_limits[x.dataset.capToken]||{},{tokens:+x.value}));document.querySelectorAll("[data-cap-percent]").forEach(x=>cli_limits[x.dataset.capPercent]=Object.assign(cli_limits[x.dataset.capPercent]||{},{percent:+x.value}));
  const r=await post("api/settings",{cli_limits,title:$("s_title").value,refresh_s:+$("s_refresh").value,theme:$("s_theme").value,judge:$("s_judge").value,parallel:$("s_par").value==="max"?"max":+$("s_par").value,team:{frontier:+$("s_tf").value,large:+$("s_tl").value,small:+$("s_ts").value},model_tiers:Object.fromEntries($("s_tiers").value.split("\n").map(l=>l.split("=").map(x=>x.trim())).filter(x=>x[0]&&x[1])),fallback:$("s_fb").value.split(",").map(x=>x.trim()).filter(Boolean),workdir:$("s_wd").value,freellm_endpoint:$("s_freellm").value,forgejo_url:$("s_forgejo").value,remote_hosts:$("s_remote_hosts").value.split(",").map(x=>x.trim()).filter(Boolean),model_priority:[...$("model-priority").querySelectorAll("[data-model]")].map(x=>x.dataset.model),project_roots:$("s_roots").value.split(/\n/).map(x=>x.trim()).filter(Boolean),pinned_projects:$("s_pinned").value.split(/\n/).map(x=>{const [name,...path]=x.split("|");return {name:name.trim(),path:path.join("|").trim()}}).filter(x=>x.name&&x.path),work_roots:$("s_work_roots").value.split(/\n/).map(x=>x.trim()).filter(Boolean),project_depth:+$("s_depth").value,project_excludes:$("s_excludes").value.split(",").map(x=>x.trim()).filter(Boolean),claude_send_enabled:$("s_claude_send").checked,judge_cli_enabled:$("s_judge_cli").checked,api_fallback:{enabled:$("s_af_en").checked,cooldowns:+$("s_af_cd").value,order:[...$("api-fb-order").querySelectorAll("[data-afb]")].map(x=>x.dataset.afb)},cli_fallback_workdir:$("s_af_wd").value,cli:c,api_key:$("s_key").value});
  if(!r.ok){toast(r.d.error);return}$("sdlg").close();toast("Impostazioni salvate");loadConf()};
function openRetry(s){$("rt").textContent=`Riprova: compito ${s.num}`;$("re").innerHTML=execOptions(s.exec);
  $("rs").value=s.max_steps||25;$("rdlg").dataset.n=s.num;$("rdlg").showModal()}
$("fr").onsubmit=async e=>{if(e.submitter&&e.submitter.value!="ok")return;e.preventDefault();
  const r=await post("api/retry",{num:+$("rdlg").dataset.n,exec:$("re").value,steps:+$("rs").value});
  if(!r.ok){toast(r.d.error);return}$("rdlg").close();toast("Riprova: "+r.d.result);loadJobs();loadDetail()};
function openNew(){$("ne").innerHTML=execOptions("auto");$("nproject").innerHTML=`<option value="">Senza progetto</option>${projectCache.map(p=>`<option value="${esc(p.name)}">${esc(p.name)}</option>`).join("")}`;$("dlg").showModal()}
async function loadJobs(){try{const r=await fetch("api/jobs");const d=await r.json();jobs=d.jobs;
  $("top").innerHTML=`<span class="tstat">${mico("steps")} ${jobs.length}</span><span class="tstat"><span class="dot ${d.running>0?"in-corso":""}" style="display:inline-block"></span> ${d.running}</span><span class="tstat">${mico("last")} ${d.queued}</span><span class="tstat">${mico("token")} ${fmt(d.tpm)}/min</span><span class="tstat"><span class="dot" style="display:inline-block;background:${d.queue?"var(--ok)":"var(--bad)"}"></span></span>`;
  renderList()}catch(e){$("top").textContent="server non raggiungibile"}}
async function loadDetail(){if(sel==null||document.body.classList.contains("ana"))return;try{const r=await fetch("api/job/"+sel);if(!r.ok)return;det=await r.json();
  $("sendb").disabled=false;const a=document.activeElement;if(!(a&&a.tagName=="SELECT"))renderHead();renderConv();renderSide();if(tab=="out")loadLogs()}catch(e){}}
$("cf").onsubmit=async e=>{e.preventDefault();const t=$("corr").value.trim();if(!t||sel==null)return;
  const r=await post("api/correct",{num:sel,text:t});$("corr").value="";$("cdlg").close();toast("Correzione inviata: "+(r.d.result||r.d.error));loadJobs();loadDetail()};
$("corr").onkeydown=e=>{if(e.key=="Enter"&&(e.ctrlKey||e.metaKey))$("cf").requestSubmit()};
$("b-proj").innerHTML=mico("grid");$("b-all").innerHTML=mico("steps");$("b-ana").innerHTML=mico("chart");$("b-set").innerHTML=mico("gear");
$("fab").innerHTML=mico("menu");$("fabcorr").innerHTML=mico("send");$("sidecol").innerHTML=mico("menu");
$("sort").value=sortMode;$("sort").onchange=e=>{sortMode=e.target.value;localStorage.setItem("sortMode",sortMode);renderList()};
$("fn").onsubmit=async e=>{if(e.submitter&&e.submitter.value!="ok")return;e.preventDefault();
  const category=$("nc").value.trim(),body=(category?"Categoria: "+category+"\n\n":"")+$("nb").value;
  const r=await post("api/new",{title:$("nt").value,body,project:$("nproject").value,prio:+$("np").value,exec:$("ne").value});
  if(!r.ok){toast(r.d.error);return}$("dlg").close();$("nt").value=$("nb").value=$("nc").value="";toast(`Compito ${r.d.num} creato: ${r.d.result}`);
  await loadJobs();sel=r.d.num;jump=true;document.body.classList.add("pick");renderList();loadDetail()};
loadPin();loadConf().then(async()=>{await loadJobs();showAllTasks()});
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def js(self, code, obj):
        return self.send(code, json.dumps(obj, ensure_ascii=False))

    def can_read_claude(self):
        return self.client_address[0] in ("127.0.0.1","::1") or not PIN or self.headers.get("X-Pin","")==PIN

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            if not name or "/" in name or name.startswith("."):
                return self.send(404, "not found")
            asset = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", name)
            try:
                data = open(asset, "rb").read()
            except OSError:
                return self.send(404, "not found")
            self.send_response(200); self.send_header("Content-Type", mimetypes.guess_type(asset)[0] or "application/octet-stream"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
        if path in ("/", "/index.html"):
            return self.send(200, PAGE, "text/html")
        if path == "/api/jobs":
            j = all_jobs()
            return self.js(200, {
                "jobs": j, "tpm": tpm_now(), "queue": queue_running(),
                "running": sum(x["state"] == "in corso" for x in j),
                "queued": sum(x["state"] == "in coda" for x in j)})
        m = re.match(r"^/api/job/(\d+)$", path)
        if m:
            d = detail(int(m.group(1)))
            return self.js(200 if d else 404, d)
        m = re.match(r"^/api/job/(\d+)/logs$", path)
        if m:
            num = int(m.group(1))
            name = next((name for n, name, _ in task_files() if n == num), None)
            if not name:
                return self.js(404, {"error": "not found"})
            return self.js(200, {"events": log_events(name), "out": read(os.path.join(LOGS, name + ".out"))})
        if path == "/api/analytics":
            return self.js(200, analytics())
        if path == "/api/git":
            return self.js(200, git_info())
        if path == "/api/settings":
            return self.js(200, {"settings": settings(), "cli": cli_status(), "models": api_models(),
                                 "key": key_hint(), "git": git_info()})
        if path == "/api/settings/roots":
            return self.js(200,{"project_roots":settings().get("project_roots",[]),"work_roots":settings().get("work_roots",[]),"remote_hosts":settings().get("remote_hosts",[]),"depth":settings().get("project_depth",5),"excludes":settings().get("project_excludes",[])})
        if path == "/api/task-projects":
            projects=project_list(); aliases={}
            for p in projects:
                aliases[p["name"]]=p["name"]; aliases[os.path.basename(p["path"])]=p["name"]; aliases[p["id"]]=p["name"]
            proposed=read_json(os.path.join(G,"task-projects-proposed.json"),{})
            tasks={str(j["num"]):j["title"] for j in all_jobs()}
            assigned=read_json(TASK_PROJECTS,{})
            proposed={n:aliases.get(p,p) for n,p in proposed.items() if n in tasks and n not in assigned}
            for num in tasks:
                if num not in assigned: proposed.setdefault(num,"")
            rules={"agent-dashboard":r"dashboard|coda|agent|claude|router|modello|freellm|ssh", "ztOS":r"ztos|ztmetro|interfaccia|menu|spegnimento|diagnostica", "oneplus2-mainline":r"kernel|telefono|porting|gpu|wifi|wi-fi|audio|adsp|usb|batter|sensor|tsens|bluetooth|\bbt\b"}
            doubtful=[]
            for num,project in proposed.items():
                title=tasks.get(num,"").lower(); hits=[aliases.get(name,name) for name,pattern in rules.items() if re.search(pattern,title)]
                if not project or len(hits)!=1 or hits[0]!=project: doubtful.append(num)
            return self.js(200,{"assigned":assigned,"proposed":proposed,"tasks":tasks,"doubtful":doubtful})
        if path == "/api/projects":
            return self.js(200, {"projects": project_list(), "roots": settings().get("project_roots", []), "proposed_task_projects": read_json(os.path.join(G,"task-projects-proposed.json"),{})})
        if path == "/api/models/usage":
            return self.js(200,FREELLM_CACHE)
        if path == "/api/models": return self.js(200,{"models":model_inventory()})
        if path == "/api/quota": return self.js(200, plan_quota())
        if path == "/api/cli-clients": return self.js(200, cli_clients())
        if path == "/api/pin": return self.js(200,{"required":bool(PIN)})
        if path == "/api/project/chat":
            q=__import__("urllib.parse",fromlist=["parse_qs"]).parse_qs(__import__("urllib.parse",fromlist=["urlsplit"]).urlsplit(self.path).query); project=(q.get("path") or [""])[0]
            if not project_home(project): return self.js(403,{"error":"progetto non consentito"})
            return self.js(200,{"messages":read_json(master_file(project),[])})
        m=re.fullmatch(r"/api/project/chat/([0-9a-f-]{36})",path)
        if m: return self.js(200 if m.group(1) in CHAT_MASTER else 404,CHAT_MASTER.get(m.group(1),{"error":"run non trovato"}))
        if path == "/api/project":
            q=__import__("urllib.parse",fromlist=["parse_qs"]).parse_qs(__import__("urllib.parse",fromlist=["urlsplit"]).urlsplit(self.path).query)
            p=project_home((q.get("path") or [""])[0])
            if not p: return self.js(403,{"error":"progetto fuori dalle radici consentite"})
            pins=settings().get("pinned_projects",PINNED_PROJECTS); pin=next((x for x in pins if os.path.realpath(os.path.expanduser(x["path"]))==os.path.realpath((q.get("path") or [""])[0])),None)
            names={p["git"].get("name"),p["git"].get("workdir"),os.path.basename((q.get("path") or [""])[0])}
            if pin: names.add(pin["name"])
            p["tasks"]=[j for j in all_jobs() if read_json(TASK_PROJECTS,{}).get(str(j["num"])) in names]
            p["task_counts"]={"in corso":sum(1 for j in p["tasks"] if j["state"]=="in corso"),"fatto":sum(1 for j in p["tasks"] if j["state"]=="fatto"),"scartato":sum(1 for j in p["tasks"] if j["discarded"] or j["kind"]=="SCARTATO")}
            p["name"]=pin["name"] if pin else "copia pubblica" if os.path.realpath((q.get("path") or [""])[0]).endswith("/publish/oneplus2-mainline") else p["git"].get("name")
            return self.js(200,p)
        if path == "/api/claude/sessions":
            if not self.can_read_claude(): return self.js(403,{"error":"PIN richiesto per leggere le chat Claude da remoto"})
            from urllib.parse import parse_qs, urlsplit
            q=parse_qs(urlsplit(self.path).query); project=(q.get("project") or [""])[0]
            if not project_home(project): return self.js(403,{"error":"progetto fuori dalle radici consentite"})
            sessions=claude_sessions(project)
            return self.js(200,{"sessions":sessions,"linked":linked_sessions(project),"enabled":bool(settings().get("claude_send_enabled"))})
        m=re.match(r"^/api/claude/session/([0-9a-fA-F-]{36})$",path)
        if m:
            if not self.can_read_claude(): return self.js(403,{"error":"PIN richiesto per leggere le chat Claude da remoto"})
            from urllib.parse import parse_qs, urlsplit
            q=parse_qs(urlsplit(self.path).query); project=(q.get("project") or [""])[0]
            if not project_home(project): return self.js(403,{"error":"progetto non consentito"})
            sid=m.group(1); matches=[]; root=os.environ.get("AGENT_CLAUDE_PROJECTS",os.path.expanduser("~/.claude/projects"))
            for base,_,files in os.walk(root):
                if sid+".jsonl" in files:
                    fp=os.path.join(base,sid+".jsonl")
                    ev=claude_events(fp)
                    cwd=next((x.get("cwd") for x in ev if x.get("cwd")), "")
                    if os.path.realpath(cwd or "/")==os.path.realpath(project) or sid in linked_sessions(project): matches=ev[-200:]; break
            return self.js(200 if matches else 404,{"events":matches,"error":"sessione non trovata" if not matches else ""})
        m=re.match(r"^/api/runs/([0-9a-f-]{36})$",path)
        if m: return self.js(200 if m.group(1) in CHAT_RUNS else 404, CHAT_RUNS.get(m.group(1),{"error":"not found"}))
        self.js(404, {"error": "not found"})

    def do_POST(self):
        local = self.client_address[0] in ("127.0.0.1", "::1")
        if not local and PIN and self.headers.get("X-Pin", "") != PIN:
            return self.js(403, {"error": "pin"})
        # same-origin only: the page's own fetch, not another site in the browser
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if origin and host and not origin.endswith("//" + host):
            return self.js(403, {"error": "origin"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > 200000: return self.js(413,{"error":"richiesta troppo grande"})
            body = json.loads(self.rfile.read(min(n, 200000)) or b"{}")
        except ValueError:
            return self.js(400, {"error": "bad json"})
        try:
            if self.path == "/api/settings/freellm/test":
                global FREELLM_CACHE
                FREELLM_CACHE=freellm_usage()
                return self.js(200,FREELLM_CACHE)
            if self.path == "/api/remote/job":
                host=str(body.get("host","")); op=body.get("op")
                if host not in settings().get("remote_hosts",[]): return self.js(403,{"error":"host SSH non autorizzato"})
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}",host) or op not in ("ping","git-status","cli"): return self.js(400,{"error":"host o operazione non validi"})
                cwd=str(body.get("cwd",""))
                if op!="ping":
                    canonical=os.path.realpath(os.path.expanduser(cwd)); roots=[os.path.realpath(os.path.expanduser(x)) for x in settings().get("project_roots",[])+settings().get("work_roots",[])]
                    if not any(canonical==root or canonical.startswith(root+os.sep) for root in roots): return self.js(403,{"error":"cwd remoto non consentito dal controller"})
                job={"op":op,"cwd":cwd,"model":body.get("model"),"prompt":body.get("prompt"),"timeout":max(5,min(1800,int(body.get("timeout",300))))}
                audit=os.path.join(G,"audit.jsonl"); os.makedirs(G,exist_ok=True)
                with open(audit,"a") as f: f.write(json.dumps({"time":time.time(),"event":"remote_job","host":host,"op":op},ensure_ascii=False)+"\n")
                try:
                    proc=subprocess.run(["ssh","-T","-o","BatchMode=yes","-o","IdentitiesOnly=yes",
                                         "-i",os.path.join(G,"ssh_key"),
                                         "-o","UserKnownHostsFile="+os.path.join(G,"known_hosts"),
                                         "-o","StrictHostKeyChecking=yes","--",host,
                                         'sh -c "python3 /opt/agent-dashboard/remote-worker.py 2>/dev/null || exec python3 $HOME/agent-dashboard/remote-worker.py"'],
                                        input=json.dumps(job),capture_output=True,text=True,timeout=job["timeout"]+15)
                    result=json.loads(proc.stdout[:100000] or "{}")
                    return self.js(200 if proc.returncode==0 else 502,{"host":host,"result":result,"exit":proc.returncode})
                except (OSError,subprocess.TimeoutExpired,ValueError) as ex: return self.js(502,{"error":str(ex)[:300]})
            if self.path == "/api/claude/send":
                if not settings().get("claude_send_enabled"): return self.js(403,{"error":"invio Claude disattivato; abilitalo da localhost"})
                if not body.get("confirm"): return self.js(400,{"error":"conferma richiesta"})
                project=os.path.realpath(str(body.get("project",""))); session=str(body.get("session","")); prompt=str(body.get("prompt",""))
                if not re.fullmatch(r"[0-9a-fA-F-]{36}",session) or not prompt or len(prompt)>20000: return self.js(400,{"error":"sessione o prompt non valido"})
                if not project_home(project): return self.js(403,{"error":"progetto fuori dalle radici consentite"})
                if any(v.get("status")=="running" and v.get("session")==session for v in CHAT_RUNS.values()): return self.js(409,{"error":"sessione già in esecuzione"})
                # Confirm session transcript exists in its project; never accept an arbitrary resume id.
                sessions=claude_sessions(project)
                if session not in [x["id"] for x in sessions]: return self.js(404,{"error":"sessione non associata al progetto"})
                rid=str(uuid.uuid4()); CHAT_RUNS[rid]={"id":rid,"session":session,"project":os.path.basename(project),"status":"queued","output":"","created":time.time()}
                audit=os.path.join(G,"audit.jsonl"); os.makedirs(G,exist_ok=True)
                with open(audit,"a") as f: f.write(json.dumps({"time":time.time(),"event":"claude_send","project":os.path.basename(project),"session":session,"run":rid,"prompt_chars":len(prompt)},ensure_ascii=False)+"\n")
                threading.Thread(target=run_claude,args=(rid,session_cwd(session) or project,session,prompt,max(5,min(1800,int(body.get("timeout",300))))),daemon=True).start()
                return self.js(202,{"run_id":rid,"status":"queued"})
            m=re.fullmatch(r"/api/runs/([0-9a-f-]{36})/stop",self.path)
            if m:
                r=CHAT_RUNS.get(m.group(1))
                if not r: return self.js(404,{"error":"run non trovato"})
                r["stop"]=True
                proc=RUN_PROCS.get(m.group(1))
                if proc and proc.poll() is None:
                    try: proc.send_signal(signal.SIGTERM)
                    except OSError: pass
                return self.js(200,{"status":"stop richiesto"})
            if self.path == "/api/new":
                title, text = str(body.get("title", "")).strip(), str(body.get("body", "")).strip()
                if not title or not text:
                    return self.js(400, {"error": "servono titolo e istruzioni"})
                num, res = new_task(title, text, int(body.get("prio", 1)), str(body.get("exec", "auto")), str(body.get("project", "")))
                return self.js(200, {"num": num, "result": res})
            if self.path == "/api/correct":
                text = str(body.get("text", "")).strip()
                if not text:
                    return self.js(400, {"error": "testo vuoto"})
                return self.js(200, {"result": correct(int(body.get("num", -1)), text)})
            if self.path == "/api/retry":
                return self.js(200, {"result": retry(int(body["num"]), body.get("exec"), body.get("steps"))})
            if self.path == "/api/forcerestart":
                return self.js(200, {"result": force_restart(int(body["num"]))})
            if self.path == "/api/kill":
                return self.js(200, {"result": kill_task(int(body["num"]))})
            if self.path == "/api/router-test":
                host = str(body.get("host", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", host):
                    return self.js(400, {"error": "alias non valido"})
                allowed = {x.strip() for x in (os.environ.get("AGENT_SSH_HOSTS", "").replace(",", " ").split()
                            + settings().get("remote_hosts", []))}
                if host not in allowed:
                    return self.js(403, {"error": "alias non autorizzato"})
                try:
                    r = subprocess.run(
                        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                         "-o", "StrictHostKeyChecking=yes", "-i", os.path.join(G, "ssh_key"),
                         "-o", "UserKnownHostsFile=" + os.path.join(G, "known_hosts"), host,
                         'sh -c "python3 /opt/agent-dashboard/remote-worker.py 2>/dev/null || exec python3 $HOME/agent-dashboard/remote-worker.py"'],
                        input=json.dumps({"op": "ping"}), capture_output=True, text=True, timeout=30)
                    d = json.loads(r.stdout or "{}")
                    return self.js(200, {"ok": bool(d.get("ok")), "worker": d.get("worker") or "",
                                          "error": "" if d.get("ok") else (r.stderr or "worker non raggiungibile")[:200]})
                except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                    return self.js(200, {"ok": False, "worker": "", "error": str(e)[:200]})
            if self.path == "/api/task":
                num=int(body["num"]); effort=body.get("effort")
                if effort is not None and effort not in ("", "low", "medium", "high", "xhigh", "max"): return self.js(400,{"error":"impegno non valido"})
                exe=body.get("exec",read_json(TASK_MODELS,{}).get(str(num),"auto"))
                if effort:
                    allowed={"cli:claude":{"low","medium","high","xhigh","max"},"cli:codex":{"low","medium","high"}}
                    if exe.startswith("cli:") and effort not in allowed.get(exe,set()): return self.js(400,{"error":"impegno non supportato da questa CLI"})
                    if not exe.startswith("cli:") and (exe=="auto" or not re.search(r"(?:gpt|o1|o3|o4|reasoning)",exe,re.I) or effort not in ("low","medium","high")): return self.js(400,{"error":"impegno non supportato dal modello"})
                set_task(num, body.get("prio"), body.get("exec"), effort)
                return self.js(200, {"result": "ok"})
            if self.path == "/api/task-project":
                num=int(body["num"]); project=str(body.get("project", ""))
                valid={p["name"] for p in project_list()} | {p["id"] for p in project_list()}
                if project and project not in valid: return self.js(403,{"error":"progetto non in elenco"})
                mp=read_json(TASK_PROJECTS,{});
                if project: mp[str(num)]=project
                else: mp.pop(str(num),None)
                write_json(TASK_PROJECTS,mp)
                PROJECTS_CACHE.update(at=0, projects=None)
                return self.js(200,{"result":"ok"})
            if self.path == "/api/project/task":
                title=str(body.get("title","")).strip(); text=str(body.get("body","")).strip(); project=str(body.get("project",""))
                allowed={x["id"] for x in project_list()}
                if project not in allowed: return self.js(403,{"error":"progetto non consentito"})
                if not title or not text: return self.js(400,{"error":"titolo e istruzioni sono obbligatori"})
                num,result=new_task(title,text,int(body.get("prio",1)),str(body.get("exec","auto")),project)
                return self.js(200,{"num":num,"result":result})
            if self.path == "/api/task-projects/apply":
                mp=read_json(TASK_PROJECTS,{}); proposed=read_json(os.path.join(G,"task-projects-proposed.json"),{}); task_nums={str(n) for n,_,_ in task_files()}; valid={p["name"] for p in project_list()}
                for row in body.get("rows",[]):
                    num=str(int(row["num"])); project=str(row.get("project",""))
                    if num not in task_nums or num in mp: continue
                    if project and project not in valid: return self.js(400,{"error":"progetto non valido"})
                    if project: mp[num]=project
                    else: mp.pop(num,None)
                write_json(TASK_PROJECTS,mp); PROJECTS_CACHE.update(at=0, projects=None); return self.js(200,{"assigned":mp})
            if self.path == "/api/project/chat":
                project=os.path.realpath(str(body.get("project",""))); prompt=str(body.get("prompt","")).strip(); executor=str(body.get("executor","auto"))
                if not project_home(project): return self.js(403,{"error":"progetto non consentito"})
                if not prompt or len(prompt)>20000: return self.js(400,{"error":"messaggio vuoto o troppo lungo"})
                allowed={x["id"] for x in model_inventory()}|{"auto"}
                if executor not in allowed: return self.js(400,{"error":"esecutore non valido"})
                effort=str(body.get("effort", ""))
                if effort not in ("", "low", "medium", "high", "xhigh", "max"): return self.js(400,{"error":"impegno del modello non valido"})
                supported=(executor=="cli:claude" or executor=="cli:codex" and effort in ("low","medium","high") or not executor.startswith("cli:") and executor!="auto" and bool(re.search(r"(?:gpt|o1|o3|o4|reasoning)",executor,re.I)) and effort in ("low","medium","high"))
                if effort and not supported: return self.js(400,{"error":"impegno non supportato dal modello scelto"})
                if executor.startswith("cli:") and not body.get("confirm"):
                    return self.js(403,{"error":"chat giudice CLI disattivata da localhost o conferma richiesta"})
                if executor!="auto":
                    selected=next((x for x in model_inventory() if x["id"]==executor),{})
                    if selected.get("state")!="disponibile" and not (selected.get("kind")=="CLI" and selected.get("state")=="n/d"):
                        return self.js(409,{"error":"modello non utilizzabile; controlla stato e motivo"})
                rid=str(uuid.uuid4()); CHAT_MASTER[rid]={"id":rid,"status":"queued","project":os.path.basename(project)}
                os.makedirs(G,exist_ok=True)
                with open(os.path.join(G,"audit.jsonl"),"a") as f: f.write(json.dumps({"time":time.time(),"event":"project_chat","project":os.path.basename(project),"executor":executor,"run":rid,"prompt_chars":len(prompt)},ensure_ascii=False)+"\n")
                threading.Thread(target=run_master,args=(rid,project,executor,prompt,effort),daemon=True).start()
                return self.js(202,{"run_id":rid,"status":"queued"})
            if self.path == "/api/settings":
                body["_local_authorized"] = local
                return self.js(200, {"settings": save_settings(body)})
        except (KeyError, ValueError, TypeError) as e:
            return self.js(400, {"error": f"richiesta non valida: {e}"})
        except OSError as e:
            # e.g. a task file not writable by the dashboard user: answer with a
            # clear JSON error instead of dropping the connection
            return self.js(500, {"error": f"errore del server: {e}"})
        self.js(404, {"error": "not found"})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"http://{HOST}:{port}", flush=True)
    ThreadingHTTPServer((HOST, port), H).serve_forever()
