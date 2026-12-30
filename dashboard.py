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
  AGENT_DASH_PIN   PIN asked to another device, for reading and for changes;
                   if empty, no PIN is asked
Files the page writes in the data folder: settings.json (shared with
agent.py: judge, CLIs), priority.json, task-models.json. The API key goes to
keyring/ (~/.config/agent-keys/keys.json, mode 600), never into the project.
A correction or a new task starts queue.sh (next to this file) if no queue runs.
"""
import base64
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
import socket
import urllib.request

import assistant
import phones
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
PIN = os.environ.pop("AGENT_DASH_PIN", "")	# popped: the queue and the agents started from here must not see it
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
TASK_DEVICES = os.path.join(G, "task-devices.json")	# task -> phone (redev.py id)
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
DEFAULTS = {"title": "Agent Dashboard", "refresh_s": 3, "theme": "dark", "judge": "", "parallel": 8, "codex_in_team": False, "fallback": ["cli:codex", "cli:claude"],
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
            "effort": read_json(TASK_EFFORT, {}).get(str(num), ""), "device": read_json(TASK_DEVICES, {}).get(str(num), "")}


def all_jobs():
    done, pr = done_set(), procs()
    prio, execs = read_json(PRIORITY, {}), read_json(TASK_MODELS, {})
    jobs = [summary(num, name, path, done, is_running(name, pr), prio, execs)
            for num, name, path in task_files()]
    api = lambda j: not str(j["exec"]).startswith("cli:")	# noqa: E731
    busy, slots = sum(j["state"] == "in corso" and api(j) for j in jobs), settings().get("parallel", 8)
    for j in jobs:
        if j["state"] == "in coda" and api(j):
            full = str(slots) != "max" and busy >= int(slots)
            j["why"] = "Aspetta un posto: %d occupati su %s" % (busy, slots) if full else "Parte entro un minuto"
    return jobs


def tpm_now():
    now, used = time.time(), 0
    for line in read(os.path.join(LOGS, "tokens.ledger")).splitlines():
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
    vibe has no codexbar support on Linux: vibe-quota.py (next to this file) emits
    the same codexbar schema from the CLI (or ~/.config/vibe/quota.json)."""
    vibe_quota = os.environ.get("AGENT_VIBE_QUOTA") or os.path.join(HERE, "vibe-quota.py")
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
            state,reason="esclusa","in avoid_prefix di model-limits.json (troppo piccolo o fatto per altro)"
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
    subprocess.Popen(["setsid", "nohup", "bash", QUEUE, str(settings().get("parallel", 8))], cwd=ROOT, env={**os.environ, "AGENT_DATA": G, "AGENT_EXTRA_ROOTS": os.pathsep.join(settings().get("work_roots", []))},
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


def set_device(num, device):
    m = read_json(TASK_DEVICES, {})
    if device:
        m[str(num)] = re.sub(r"[^a-z0-9_-]", "", device)[:60]
    else:
        m.pop(str(num), None)
    write_json(TASK_DEVICES, m)


def phone_files(device):
    """The latest readings of a phone as files the agents can open (masked by redev.py), and the sources of its
    model fetched in the background. Returns the lines to add to a task."""
    dev = redev(op="device", id=device)
    if "error" in dev:
        return ""
    d, out = with_media(dev["device"]), os.path.join(G, "phones", device)
    os.makedirs(out, exist_ok=True)
    seen = {}
    for run in dev["runs"]:	# newest first: a reading made in another state is still good
        for f in run["files"]:
            if f["ok"] and f["name"] in phones.HARDWARE and f["name"] not in seen:
                seen[f["name"]] = f["label"]
                with open(os.path.join(out, f["name"] + ".txt"), "w") as fh:
                    fh.write(redev(op="file", id=device, run=run["run"], name=f["name"]).get("text", ""))
    for old in glob.glob(os.path.join(out, "*.txt")):
        if os.path.basename(old)[:-4] not in seen:
            os.remove(old)
    write_json(os.path.join(out, "scheda.json"), {k: d.get(k) for k in ("name", "brand", "model", "codename", "drivers")})
    if d.get("codename"):
        threading.Thread(target=lambda: phones.sources(d["codename"], lambda t: None), daemon=True).start()
    code = phones.folder(d.get("codename", ""))
    return ("\n\n## Dati del telefono\n%s. Letture già fatte, in `%s/`: %s.\nSorgenti del modello: `%s`; Linux mainline: `%s`.\n"
            "Se una cartella manca, scrivilo in \"Da fare\" e vai avanti con il resto.\n") % (
        d["name"] or d["media"].get("title") or d.get("model") or "Telefono", out,
        ", ".join("%s.txt (%s)" % x for x in seen.items()) or "solo scheda.json, il telefono non è ancora stato letto",
        os.path.join(phones.WORK, "telefoni", code or "<nome in codice>"), os.path.join(phones.WORK, "linux"))


def new_task(title, body, prio=1, exe="auto", project="", device=""):
    nums = [n for n, _, _ in task_files()]
    num = (max(nums) + 1) if nums else 1
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "compito"
    path = os.path.join(TASKS, "%02d-%s.md" % (num, slug))
    try:
        extra = phone_files(device) if device else ""
    except (OSError, KeyError, ValueError):
        extra = ""	# the task is worth more than its attachments
    with open(path, "w") as f:
        f.write("# Compito %d — %s\n%s\n%s" % (num, title.strip(), body.strip(), extra))
    set_task(num, prio, exe)
    if device:
        set_device(num, device)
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
    jobs = all_jobs()	# once: it reads every task, and there is one project per repo
    for p in found.values():
        aliases={p["id"],p["name"],os.path.basename(p["path"])}
        pin=next((x for x in pins if os.path.realpath(os.path.expanduser(x.get("path","")))==p["path"]),None)
        if pin: aliases.add(pin["name"])
        p["tasks"] = [j for j in jobs if mapping.get(str(j["num"])) in aliases]
        p["last_commit"]=(p["git"].get("log") or [{}])[0].get("subject", "")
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


WEB = os.path.join(HERE, "static", "app")	# the page: plain ES modules, nothing to build
REDEV_SOCK = os.environ.get("REDEV_SOCK", "/run/redev/sock")
MEDIA = os.path.join(G, "device-media")	# photos of the phone models


def with_media(d):
    """A phone's card plus the commercial name of its model and the owner's photo."""
    d["media"] = {**phones.media(d, MEDIA), "photo": phones.own_photo(d["id"], MEDIA)}
    return d


def generate_tasks(dev, goal, top):
    """The AI writes tasks for a phone from its latest readings (phones.py)."""
    run = next((r for r in dev["runs"] if r.get("files")), None)
    reads = {f["name"]: redev(op="file", id=dev["device"]["id"], run=run["run"], name=f["name"]).get("text", "")
             for f in run["files"] if f["ok"] and f["name"] in phones.USEFUL} if run else {}
    d = with_media(dev["device"])
    d["title"] = d["name"] or d["media"].get("title") or ""
    mine = read_json(TASK_DEVICES, {})
    old = [title_of(read(p, 300), n) for num, n, p in task_files() if mine.get(str(num)) == d["id"]]

    def create(title, body):
        num = new_task(title, body, device=d["id"])[0]
        steps = read_json(TASK_STEPS, {})
        steps[str(num)] = 60
        write_json(TASK_STEPS, steps)
        return num
    phones.generate(d, reads, old, goal, top, G, create)


def redev(**q):
    """One question to redev.py, the service that owns the USB bench."""
    try:
        with socket.socket(socket.AF_UNIX) as c:
            c.settimeout(15)
            c.connect(REDEV_SOCK)
            c.sendall(json.dumps(q).encode() + b"\n")
            return json.loads(b"".join(iter(lambda: c.recv(65536), b"")))
    except FileNotFoundError:
        return {"error": "Il servizio dei telefoni non è installato su questo server"}
    except (OSError, ValueError):
        return {"error": "Il servizio dei telefoni non risponde"}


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

    def pin_ok(self):
        return self.client_address[0] in ("127.0.0.1","::1") or not PIN or self.headers.get("X-Pin","")==PIN

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            path = "/static/app/index.html"
        m = re.fullmatch(r"/static/app/([a-z]+\.(?:html|js|css))", path)
        if m:
            try:
                with open(os.path.join(WEB, m.group(1)), "rb") as f:
                    return self.send(200, f.read(), {"html": "text/html", "js": "text/javascript", "css": "text/css"}[m.group(1).rsplit(".", 1)[1]])
            except OSError:
                return self.send(404, "not found")
        if path.startswith("/api/") and not self.pin_ok():
            return self.js(403, {"error": "pin"})
        if path == "/api/assistant":
            return self.js(200, assistant.status())
        if path == "/api/assistant/commands":
            return self.js(200, assistant.commands())
        m = re.fullmatch(r"/api/assistant/([0-9a-f-]{36})", path)
        if m:
            return self.js(200, assistant.read_chat(m.group(1)))
        if path == "/api/devices":
            d = redev(op="list")
            for x in d.get("devices", []):
                with_media(x)
            return self.js(200, d)
        m = re.fullmatch(r"/api/device-photo/(foto-[a-z0-9_-]{1,60}\.jpeg)", path)
        if m:
            try:
                with open(os.path.join(MEDIA, m.group(1)), "rb") as f:
                    return self.send(200, f.read(), "image/jpeg")
            except OSError:
                return self.js(404, {"error": "not found"})
        m = re.fullmatch(r"/api/device/([a-z0-9_-]{1,60})(?:/(\d{8}-\d{6})/([a-z]{1,30}))?", path)
        if m:
            d = redev(op="file", id=m.group(1), run=m.group(2), name=m.group(3)) if m.group(2) else redev(op="device", id=m.group(1))
            if "device" in d:
                with_media(d["device"])
                d["gen"] = phones.gen.get(m.group(1))
            return self.js(404 if "error" in d else 200, d)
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
            names.discard(None)	# or every task without a project would match
            p["tasks"]=[j for j in all_jobs() if read_json(TASK_PROJECTS,{}).get(str(j["num"])) in names]
            p["task_counts"]={"in corso":sum(1 for j in p["tasks"] if j["state"]=="in corso"),"fatto":sum(1 for j in p["tasks"] if j["state"]=="fatto"),"scartato":sum(1 for j in p["tasks"] if j["discarded"] or j["kind"]=="SCARTATO")}
            p["name"]=pin["name"] if pin else "copia pubblica" if os.path.realpath((q.get("path") or [""])[0]).endswith("/publish/oneplus2-mainline") else p["git"].get("name")
            return self.js(200,p)
        if path == "/api/claude/sessions":
            from urllib.parse import parse_qs, urlsplit
            q=parse_qs(urlsplit(self.path).query); project=(q.get("project") or [""])[0]
            if not project_home(project): return self.js(403,{"error":"progetto fuori dalle radici consentite"})
            sessions=claude_sessions(project)
            return self.js(200,{"sessions":sessions,"linked":linked_sessions(project),"enabled":bool(settings().get("claude_send_enabled"))})
        m=re.match(r"^/api/claude/session/([0-9a-fA-F-]{36})$",path)
        if m:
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
        if not self.pin_ok():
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
            if self.path in ("/api/device/recon", "/api/device/name", "/api/device/join", "/api/device/private"):
                d = redev(op=self.path.rsplit("/", 1)[1], id=str(body.get("id", "")), name=str(body.get("name", "")), into=str(body.get("into", "")))
                if self.path == "/api/device/join" and "error" not in d:	# its tasks follow it
                    m = read_json(TASK_DEVICES, {})
                    write_json(TASK_DEVICES, {n: body["into"] if x == body["id"] else x for n, x in m.items()})
                return self.js(409 if "error" in d else 200, d)
            if self.path.startswith("/api/assistant/"):
                op, text = self.path[len("/api/assistant/"):], lambda k: str(body.get(k, ""))
                d = assistant.send(text("chat"), text("text"), text("model"), text("effort"), body.get("plan") is True, text("pony")) if op == "send" else assistant.delete(text("chat")) if op == "delete" else assistant.stop(text("chat")) if op == "stop" \
                    else assistant.login_start() if op == "login" else assistant.login_code(text("code").strip()) if op == "code" \
                    else (assistant.login_stop(), {"result": "annullato"})[1] if op == "cancel" else {"error": "operazione sconosciuta"}
                return self.js(409 if "error" in d else 200, d)
            if self.path == "/api/device/photo":	# a small JPEG made by the page; empty = back to the drawing
                try:
                    data = base64.b64decode(str(body.get("data", "")), validate=True)
                except ValueError:
                    data = b"?"
                if data and not data.startswith(b"\xff\xd8\xff") or "error" in redev(op="device", id=str(body.get("id", ""))):
                    return self.js(400, {"error": "foto non valida"})
                phones.own_photo(str(body["id"]), MEDIA, data)
                return self.js(200, {"result": "ok"})
            if self.path == "/api/device/propose":	# only Claude: the Assistant's key, or the owner's PIN (Claude on his computer)
                if not (assistant.TOKEN == self.headers.get("X-Claude", "") or PIN and self.headers.get("X-Pin", "") == PIN):
                    return self.js(403, {"error": "solo Claude può chiedere di scrivere su un telefono"})
                d = redev(op="propose", id=str(body.get("id", "")), cmd=str(body.get("cmd", "")), why=str(body.get("why", "")))
                return self.js(409 if "error" in d else 200, d)
            if self.path in ("/api/device/decide", "/api/device/boot", "/api/device/reboot"):	# only the owner, from the page: the PIN is asked here even to local processes
                if not PIN or self.headers.get("X-Pin", "") != PIN or self.headers.get("X-Page", "") != "1":
                    return self.js(403, {"error": "la conferma si dà dalla pagina"})
                d = redev(op=self.path.rsplit("/", 1)[1], id=str(body.get("id", "")), name=str(body.get("name", ""))) if self.path.endswith("boot") else redev(op="decide", id=str(body.get("id", "")), n=body.get("n"), ok=body.get("ok") is True)
                return self.js(409 if "error" in d else 200, d)
            if self.path == "/api/device/generate":
                i = str(body.get("id", ""))
                if (phones.gen.get(i) or {}).get("state") == "lavora":
                    return self.js(409, {"error": "la generazione è già in corso"})
                dev = redev(op="device", id=i)
                if "error" in dev:
                    return self.js(409, dev)
                phones.gen[i] = {"state": "lavora", "text": "Avvio", "tasks": []}
                threading.Thread(target=generate_tasks, args=(dev, str(body.get("goal", ""))[:1500], max(1, min(15, int(body.get("max") or 8)))), daemon=True).start()
                return self.js(202, phones.gen[i])
            if self.path == "/api/new":
                title, text = str(body.get("title", "")).strip(), str(body.get("body", "")).strip()
                if not title or not text:
                    return self.js(400, {"error": "servono titolo e istruzioni"})
                num, res = new_task(title, text, int(body.get("prio", 1)), str(body.get("exec", "auto")), str(body.get("project", "")), str(body.get("device", "")))
                return self.js(200, {"num": num, "result": res})
            if self.path == "/api/task-device":
                set_device(int(body["num"]), str(body.get("device", "")))
                return self.js(200, {"result": "ok"})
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
                body["_local_authorized"] = self.client_address[0] in ("127.0.0.1", "::1")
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
