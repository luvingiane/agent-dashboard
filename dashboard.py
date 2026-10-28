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
  AGENT_DASH_PIN   PIN asked for changes coming from another device; without
                   it, other devices can only look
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
LIMITS = os.path.join(HERE, "model-limits.json")
QUEUE = os.path.join(HERE, "queue.sh")
KEY_NAME = "llm"

CLIS = {	# subscription CLIs (agent.py knows how to call them)
    "claude": {"cmd": "claude", "label": "Claude Code"},
    "codex": {"cmd": "codex", "label": "Codex CLI"},
    "gemini": {"cmd": "gemini", "label": "Gemini CLI"},
}
DEFAULTS = {"title": "Agent Dashboard", "refresh_s": 3, "theme": "dark", "judge": "",
            "workdir": "", "cli": {k: {"enabled": False, "cmd": v["cmd"]} for k, v in CLIS.items()}}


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
        elif k in s:
            s[k] = v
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
        if "agent.py" in cmd or "queue.sh" in cmd:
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
    """The runner's per-step lines for a task."""
    ev = []
    for line in read(os.path.join(LOGS, name + ".jsonl")).splitlines():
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
    return any(re.search(r"agent\.py .*tasks/%s\.md" % re.escape(name), c) for c in pr)


def summary(num, name, path, done, running, prio, execs):
    text = read(path)
    ev = log_events(name)
    models, tokens, times = {}, 0, []
    for e in ev:
        if "msg" in e:
            m = e.get("picked") or e.get("model") or "?"
            models[m] = models.get(m, 0) + 1
            tokens += ((e.get("usage") or {}).get("total_tokens") or 0)
        if e.get("t"):
            times.append(e["t"])
    out_tail = read(os.path.join(LOGS, name + ".out"))[-3000:]
    if running:
        state = "in corso"
    elif num in done:
        state = "fatto"
    elif ev or out_tail:
        state = "fermo"	# ran, ended without finishing (step limit, errors)
    else:
        state = "in coda"
    logf = os.path.join(LOGS, name + ".jsonl")
    if not times and os.path.exists(logf):
        times = [os.path.getctime(logf), os.path.getmtime(logf)]
    rv = review_of(name)
    return {"num": num, "name": name, "title": title_of(text, name), "state": state,
            "models": models, "tokens": tokens, "steps": sum(models.values()),
            "start": min(times) if times else None, "end": max(times) if times else None,
            "verdict": rv["verdict"], "kind": verdict_kind(rv["verdict"]),
            "discarded": any(r["discarded"] for r in reports_of(text)),
            "prio": int(prio.get(str(num), 1)), "exec": execs.get(str(num), "auto")}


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
            return {"summary": summary(n, name, path, done_set(), is_running(name, procs()), prio, execs),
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


def api_models():
    return read_json(LIMITS, {}).get("prefer", [])


def git_info():
    wd = workdir()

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
    log = []
    for line in g("log", "-8", "--pretty=format:%h\x1f%s\x1f%ct\x1f%an").splitlines():
        h, s, t, a = (line.split("\x1f") + ["", "", "0", ""])[:4]
        log.append({"hash": h, "subject": s, "t": int(t or 0), "author": a})
    dirty = [l for l in g("status", "--porcelain").splitlines() if l.strip()]
    return {"repo": True, "dir": wd, "name": os.path.basename(top), "branch": g("branch", "--show-current"),
            "remote": remote, "log": log, "dirty": len(dirty), "commits": int(g("rev-list", "--count", "HEAD") or 0)}


def key_hint():
    if not kr:
        return {"available": False, "hint": ""}
    k = kr.get_key(KEY_NAME) or ""
    return {"available": True, "hint": ("••••" + k[-4:]) if k else ""}


def queue_running():
    return any("queue.sh" in c for c in procs())


def start_queue():
    if queue_running():
        return "coda già attiva"
    log = os.path.join(LOGS, "queue-dash-%d.log" % int(time.time()))
    subprocess.Popen(["setsid", "nohup", "bash", QUEUE, "2"], cwd=ROOT, env={**os.environ, "AGENT_DATA": G},
                     stdout=open(log, "w"), stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    return "coda avviata"


def set_task(num, prio=None, exe=None):
    if prio is not None:
        p = read_json(PRIORITY, {})
        p[str(num)] = max(0, min(2, int(prio)))
        write_json(PRIORITY, p)
    if exe is not None:
        e = read_json(TASK_MODELS, {})
        if exe in ("", "auto"):
            e.pop(str(num), None)
        else:
            e[str(num)] = re.sub(r"[^\w.:/+-]", "", str(exe))[:120]
        write_json(TASK_MODELS, e)


def new_task(title, body, prio=1, exe="auto"):
    nums = [n for n, _, _ in task_files()]
    num = (max(nums) + 1) if nums else 1
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "compito"
    path = os.path.join(TASKS, "%02d-%s.md" % (num, slug))
    with open(path, "w") as f:
        f.write("# Compito %d — %s\n%s\n" % (num, title.strip(), body.strip()))
    set_task(num, prio, exe)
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


def save_settings(body):
    s = settings()
    for k in ("title", "theme", "judge", "workdir"):
        if k in body:
            s[k] = str(body[k])[:300]
    if "refresh_s" in body:
        s["refresh_s"] = max(1, min(60, int(body["refresh_s"] or 3)))
    for c, cv in (body.get("cli") or {}).items():
        if c in s["cli"] and isinstance(cv, dict):
            if "enabled" in cv:
                s["cli"][c]["enabled"] = bool(cv["enabled"])
            if cv.get("cmd"):
                s["cli"][c]["cmd"] = re.sub(r"[^\w./+-]", "", str(cv["cmd"]))[:200]
    write_json(SETTINGS, s)
    _cli_cache["t"] = 0
    key = str(body.get("api_key") or "").strip()
    if key and kr:
        kr.set_key(KEY_NAME, key)
    return s


PAGE = r"""<!doctype html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Agent Dashboard</title>
<style>
:root{--bg:#171717;--side:#0f0f0f;--panel:#1e1e1e;--line:#2c2c2c;--text:#e8e8e8;--dim:#9a9a9a;--in:#141414;
--acc:#4fa3ff;--ok:#3fbf6f;--run:#f0b429;--bad:#ef5350;--bub:#262626;--me:#1d3557;--code:#161616;--hov:#1b1b1b;--sel:#262626}
[data-theme=light]{--bg:#f6f6f4;--side:#ecebe8;--panel:#ffffff;--line:#dcdad5;--text:#1d1d1b;--dim:#6b6a66;--in:#ffffff;
--acc:#1f6fd1;--ok:#1f8f4e;--run:#b07a00;--bad:#c62828;--bub:#efeeea;--me:#dbe8fb;--code:#f3f2ee;--hov:#e4e2dd;--sel:#dcdad5}
*{box-sizing:border-box}html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
display:grid;grid-template-columns:300px 1fr 380px;grid-template-rows:100%;overflow:hidden}
aside,main,section{min-height:0;display:flex;flex-direction:column}
aside{background:var(--side);border-right:1px solid var(--line)}
.brand{padding:14px 14px 6px;font-weight:600;font-size:15px;display:flex;align-items:flex-start;gap:8px}
.brand .bt{flex:1;min-width:0}
.brand small{display:block;color:var(--dim);font-weight:400;font-size:12px;margin-top:2px}
.icon{background:none;border:1px solid var(--line);color:var(--text);border-radius:9px;width:34px;height:34px;cursor:pointer;font-size:16px;flex:none}
.icon:hover,.icon.on{border-color:var(--acc)}
.proj{margin:0 12px 6px;font-size:12px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.newbtn{margin:6px 12px 8px;padding:9px;border:1px solid var(--line);border-radius:10px;background:var(--panel);
color:var(--text);cursor:pointer;text-align:left;font-size:14px}.newbtn:hover{border-color:var(--acc)}
.search{margin:0 12px 8px;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--in);color:var(--text);font:inherit}
.filters{display:flex;gap:4px;padding:0 12px 8px;overflow-x:auto}
.filters button{background:none;border:1px solid var(--line);color:var(--dim);border-radius:12px;padding:2px 9px;cursor:pointer;font-size:12px;white-space:nowrap}
.filters button.on{color:var(--text);border-color:var(--acc)}
#list{overflow-y:auto;flex:1;padding:0 6px 10px}
.item{padding:8px 10px;border-radius:8px;cursor:pointer;display:flex;gap:8px;align-items:flex-start}
.item:hover{background:var(--hov)}.item.sel{background:var(--sel)}
.dot{width:8px;height:8px;border-radius:50%;margin-top:6px;flex:none;background:var(--dim)}
.dot.in-corso{background:var(--run);animation:p 1.2s infinite}.dot.fatto{background:var(--ok)}
.dot.fermo{background:var(--bad)}.dot.in-coda{background:#888}
@keyframes p{50%{opacity:.3}}
.item .t{font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .m{font-size:11px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;align-items:center;gap:4px;margin-top:2px}
.item .tw{min-width:0;flex:1}
.prio{font-size:10px;padding:0 5px;border-radius:6px;border:1px solid var(--bad);color:var(--bad)}
.prio.low{border-color:var(--dim);color:var(--dim)}
main{border-right:1px solid var(--line)}
.head{padding:12px 18px;border-bottom:1px solid var(--line)}
.head h2{margin:0;font-size:16px}.head .meta{color:var(--dim);font-size:12px;margin-top:6px;display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.head select{background:var(--in);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:3px 6px;font-size:12px;max-width:180px}
.back{display:none;margin-bottom:8px}
.badge{display:inline-block;padding:1px 7px;border-radius:9px;font-size:11px;border:1px solid var(--line)}
.badge.ok{color:var(--ok);border-color:var(--ok)}.badge.bad{color:var(--bad);border-color:var(--bad)}
.badge.run{color:var(--run);border-color:var(--run)}
#conv{flex:1;overflow-y:auto;padding:18px}
.msg{max-width:860px;margin:0 auto 14px}
.who{font-size:12px;color:var(--dim);margin-bottom:4px;display:flex;align-items:center;gap:6px}
.bubble{background:var(--bub);border-radius:12px;padding:10px 14px;word-wrap:break-word;overflow-x:auto}
.bubble.task{background:var(--me)}
.bubble.review{border:1px solid #6a4fc6}
.act{max-width:860px;margin:0 auto 6px;font-size:13px;color:var(--dim);padding-left:30px;overflow-wrap:anywhere}
.act details summary{cursor:pointer;list-style:none}.act details summary::-webkit-details-marker{display:none}
.act details summary:hover{color:var(--text)}
.act pre{margin:6px 0;padding:8px 10px;background:var(--code);border:1px solid var(--line);border-radius:8px;max-height:300px;overflow:auto;white-space:pre-wrap;color:var(--text);font-size:12px}
.note{max-width:860px;margin:0 auto 12px;font-size:12px;color:var(--run);border-left:3px solid var(--run);padding:4px 10px}
.composer{border-top:1px solid var(--line);padding:12px 18px}
.composer form{max-width:860px;margin:0 auto;display:flex;gap:8px}
textarea{flex:1;resize:none;height:62px;border-radius:12px;border:1px solid var(--line);background:var(--in);color:var(--text);padding:10px;font:inherit;min-width:0}
.send{flex:none;border:0;border-radius:10px;background:var(--acc);color:#fff;padding:0 16px;cursor:pointer;font-weight:600;min-height:38px;font-size:14px}
.send:disabled{opacity:.4}
.hint{max-width:860px;margin:5px auto 0;font-size:11px;color:var(--dim)}
section{background:var(--panel)}
.tabs{display:flex;border-bottom:1px solid var(--line)}
.tabs button{flex:1;background:none;border:0;color:var(--dim);padding:11px 4px;cursor:pointer;font-size:13px;border-bottom:2px solid transparent}
.tabs button.on{color:var(--text);border-bottom-color:var(--acc)}
#side{flex:1;overflow-y:auto;padding:14px 16px;font-size:14px}
.md{font-size:14px;line-height:1.6;overflow-wrap:anywhere}
.md h1,.md h2,.md h3,.md h4{margin:14px 0 6px;line-height:1.3}.md h1{font-size:18px}.md h2{font-size:16px}.md h3,.md h4{font-size:14px}
.md p{margin:6px 0}.md ul,.md ol{margin:6px 0;padding-left:22px}.md li{margin:2px 0}
.md code{background:var(--code);border:1px solid var(--line);border-radius:5px;padding:0 4px;font-size:12.5px}
.md pre{background:var(--code);border:1px solid var(--line);border-radius:8px;padding:10px;overflow:auto;font-size:12.5px;line-height:1.45}
.md pre code{border:0;padding:0;background:none}
.md table{border-collapse:collapse;margin:8px 0;font-size:13px;display:block;overflow-x:auto}
.md th,.md td{border:1px solid var(--line);padding:5px 8px;text-align:left;vertical-align:top}
.md th{background:var(--code)}.md blockquote{margin:6px 0;padding:2px 10px;border-left:3px solid var(--acc);color:var(--dim)}
.md hr{border:0;border-top:1px solid var(--line);margin:12px 0}.md a{color:var(--acc)}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.stat{background:var(--code);border:1px solid var(--line);border-radius:8px;padding:7px 9px}
.stat b{display:block;font-size:16px}.stat span{font-size:11px;color:var(--dim)}
h4{margin:14px 0 6px;font-size:13px}
.empty{color:var(--dim);text-align:center;margin-top:30vh}
.mi{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:50%;color:#fff;font-size:11px;font-weight:700;flex:none}
.mi.s{width:16px;height:16px;font-size:9px}
#chat{display:flex;flex-direction:column;flex:1;min-height:0}
#ana{flex:1;overflow-y:auto;padding:18px 22px;display:none}
body.ana #ana{display:block}body.ana #chat{display:none}body.ana section{display:none}body.ana{grid-template-columns:300px 1fr}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.card b{display:flex;align-items:center;gap:6px;font-size:20px;overflow:hidden;white-space:nowrap}.card span{font-size:12px;color:var(--dim)}
.rank{width:100%;border-collapse:collapse;font-size:13px;margin-bottom:8px}
.rank th{text-align:left;color:var(--dim);font-weight:500;border-bottom:1px solid var(--line);padding:6px;white-space:nowrap}
.rank th[data-s]{cursor:pointer}.rank th.on{color:var(--text)}
.rank td{border-bottom:1px solid var(--line);padding:6px;vertical-align:middle}
.bar{height:8px;border-radius:4px;background:var(--acc);min-width:2px}
.barw{background:var(--code);border-radius:4px;width:100%;min-width:60px;margin-top:3px}
.chart{display:flex;align-items:flex-end;gap:6px;height:140px;border-bottom:1px solid var(--line);padding-top:16px;margin-bottom:4px}
.chart div{flex:1;background:var(--acc);border-radius:4px 4px 0 0;min-height:2px;position:relative}
.chart div span{position:absolute;top:-16px;left:50%;transform:translateX(-50%);font-size:10px;color:var(--dim);white-space:nowrap}
.xl{display:flex;gap:6px;font-size:10px;color:var(--dim)}.xl span{flex:1;text-align:center;overflow:hidden}
.git ul{padding-left:18px}.git li{margin:3px 0}.git code{font-size:12px}
dialog{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:14px;width:min(680px,94vw);padding:18px;max-height:90vh}
dialog::backdrop{background:#0009}
dialog input,dialog textarea,dialog select{width:100%;margin:4px 0 10px;border-radius:8px;border:1px solid var(--line);background:var(--in);color:var(--text);padding:9px;font:inherit}
dialog textarea{height:200px;resize:vertical}
dialog label{font-size:13px;color:var(--dim)}
.two{display:grid;grid-template-columns:1fr 1fr;gap:0 10px}
.clirow{display:flex;align-items:center;gap:10px;border:1px solid var(--line);border-radius:10px;padding:8px 10px;margin-bottom:6px;flex-wrap:wrap}
.clirow input[type=checkbox]{width:auto;margin:0 4px 0 0}.clirow input[type=text]{margin:0;width:130px}
.clirow .ci{flex:1;min-width:140px;font-size:13px}.clirow .ci small{display:block;color:var(--dim);overflow-wrap:anywhere}
.row{display:flex;gap:8px;justify-content:flex-end}
.btn2{background:none;border:1px solid var(--line);color:var(--text);border-radius:10px;padding:8px 14px;cursor:pointer;font-size:14px}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#333;color:#fff;padding:8px 14px;border-radius:10px;display:none;z-index:9;max-width:90vw}
@media (max-width:1100px){body{grid-template-columns:260px 1fr}section{display:none}body.ana{grid-template-columns:260px 1fr}}
/* phone: one screen at a time — the list, or a task (conversation + tabs), or analytics */
@media (max-width:768px){
 body,body.ana{display:block;overflow:visible;height:auto;font-size:16px}
 html,body{height:auto;min-height:100%}
 aside{min-height:100vh;border:0}
 main,section{display:none;border:0}
 body.pick aside,body.ana aside{display:none}
 body.pick main{display:flex}body.pick section{display:flex;border-top:1px solid var(--line)}
 body.ana main{display:flex}body.ana section{display:none}
 #conv{flex:none;overflow:visible;padding:14px}#side{overflow:visible}
 .head{position:sticky;top:0;background:var(--bg);z-index:2;padding:10px 14px}
 .back{display:inline-block}.item{padding:12px 10px}.item .t{font-size:15px}.item .m{font-size:13px}
 .send,.newbtn,.btn2{min-height:44px}.icon{width:44px;height:44px}
 .search,.newbtn{font-size:16px}.filters button{font-size:14px;padding:6px 12px}
 .tabs{position:sticky;top:0;background:var(--panel);z-index:1}.tabs button{padding:14px 4px;font-size:15px}
 .composer{position:sticky;bottom:0;background:var(--bg);padding:10px 14px calc(10px + env(safe-area-inset-bottom))}
 textarea{font-size:16px;height:52px}
 .act{padding-left:0}.md{font-size:16px}.two{grid-template-columns:1fr}
 #ana{padding:14px}.head select{max-width:none}
}
</style></head><body>
<aside>
  <div class="brand"><div class="bt"><span id="ttl">Agent Dashboard</span><small id="top">…</small></div>
    <button class="icon" id="anab" title="Analytics">📊</button><button class="icon" id="setb" title="Impostazioni">⚙</button></div>
  <div class="proj" id="proj"></div>
  <button class="newbtn" onclick="openNew()">＋ Nuovo compito</button>
  <input class="search" id="q" placeholder="Cerca compiti…" oninput="renderList()">
  <div class="filters" id="filters"></div>
  <div id="list"></div>
</aside>
<main>
 <div id="chat">
  <div class="head" id="head"><h2>Seleziona un compito</h2><div class="meta"></div></div>
  <div id="conv"><div class="empty">Nessun compito selezionato</div></div>
  <div class="composer"><form id="fc">
    <textarea id="corr" placeholder="Correzione per l'agente: il compito riparte con questa nota… (Ctrl+Invio)"></textarea>
    <button class="send" id="sendb" disabled>Invia</button></form>
    <div class="hint">La correzione viene aggiunta al compito e il compito torna in coda.</div></div>
 </div>
 <div id="ana"></div>
</main>
<section>
  <div class="tabs"><button class="on" data-t="info">Dettagli</button><button data-t="rep">Report</button>
  <button data-t="rev">Revisione</button><button data-t="out">Log</button></div>
  <div id="side"></div>
</section>
<dialog id="dlg"><form method="dialog" id="fn">
  <h3 style="margin-top:0">Nuovo compito</h3>
  <label>Titolo</label><input id="nt" required placeholder="es. Wi-Fi: controlla il clock di riferimento">
  <div class="two"><div><label>Priorità</label><select id="np"><option value="2">alta</option><option value="1" selected>normale</option><option value="0">bassa</option></select></div>
  <div><label>Chi lo esegue</label><select id="ne"></select></div></div>
  <label>Istruzioni (file, righe, report da scrivere dentro la cartella dati, tra apici inversi)</label>
  <textarea id="nb" required></textarea>
  <div class="row"><button class="btn2" value="cancel" formnovalidate>Annulla</button>
  <button class="send" value="ok">Crea e avvia</button></div></form></dialog>
<dialog id="sdlg"><form method="dialog" id="fs">
  <h3 style="margin-top:0">Impostazioni</h3>
  <div class="two"><div><label>Titolo</label><input id="s_title"></div>
  <div><label>Aggiornamento (secondi)</label><input id="s_refresh" type="number" min="1" max="60"></div>
  <div><label>Tema</label><select id="s_theme"><option value="dark">scuro</option><option value="light">chiaro</option></select></div>
  <div><label>Modello giudice (revisioni)</label><select id="s_judge"></select></div></div>
  <label>Cartella del progetto (per git)</label><input id="s_wd" placeholder="vuoto = cartella sopra i dati">
  <h4>Modelli in abbonamento (CLI)</h4>
  <div id="s_cli"></div>
  <div class="hint" style="margin:0 0 10px">Una CLI attiva può fare da giudice o eseguire un compito intero (menu "Chi lo esegue"). Se non è installata o è al limite, il giudice torna al miglior modello API.</div>
  <label>Chiave API (gateway dei modelli) <span id="s_keyhint"></span></label>
  <input id="s_key" type="password" autocomplete="off" placeholder="lascia vuoto per non cambiarla">
  <div class="row"><button class="btn2" value="cancel" formnovalidate>Annulla</button>
  <button class="send" value="ok">Salva</button></div></form></dialog>
<div id="toast"></div>
<script>
let jobs=[],sel=null,det=null,tab="info",filt="tutti",jump=true,conf={},cli={},apim=[],timer=null,anaSort="quality";
const $=id=>document.getElementById(id);
const phone=()=>matchMedia("(max-width:768px)").matches;
function pinHdr(){let p="";try{p=localStorage.getItem("agentPin")||""}catch(e){}
  if(!/^(127\.0\.0\.1|localhost|\[::1\])$/.test(location.hostname)&&!p){p=prompt("PIN")||"";try{localStorage.setItem("agentPin",p)}catch(e){}}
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
const PROV=[[/claude|anthropic/i,"C","#d97757"],[/qwen/i,"Q","#7c3aed"],[/deepseek/i,"D","#4d6bfe"],[/agnes/i,"A","#0f9d76"],
 [/gpt|openai|codex/i,"O","#3a3a3a"],[/mistral|devstral|ministral/i,"M","#f97316"],[/nemotron|nvidia/i,"N","#5f9900"],
 [/gemini|gemma|google/i,"G","#4285f4"],[/llama|meta/i,"L","#0866ff"],[/dots/i,"•","#db2777"],[/kimi|moonshot/i,"K","#334155"],
 [/glm|zhipu/i,"Z","#2563eb"],[/grok|xai/i,"X","#111"],[/^auto$|router/i,"⚙","#666"]];
function mi(m,small){m=m||"?";const p=PROV.find(([r])=>r.test(m))||[0,(m.replace(/^.*\//,"")[0]||"?").toUpperCase(),"#777"];
  return `<span class="mi${small?" s":""}" style="background:${p[2]}" title="${esc(m)}">${esc(p[1])}</span>`}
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
   case"read_file":return `📄 Legge ${c(a.path)}${a.start||a.offset?` dalla riga ${esc(a.start||a.offset)}`:""}${a.end?` alla ${esc(a.end)}`:""}${a.lines||a.limit?` (${esc(a.lines||a.limit)} righe)`:""}`;
   case"grep":return `🔎 Cerca ${c(a.pattern)}${a.path?` in ${c(a.path)}`:""}`;
   case"list_dir":return `📁 Guarda la cartella ${c(a.path)}`;
   case"write_file":return `✍️ Scrive ${c(a.path)}${a.content?` (${String(a.content).length} caratteri)`:""}`;
   case"run":return `⚙️ Esegue ${c(a.cmd||a.command)}`;
   default:{const k=Object.keys(a);return `🛠 ${esc(tool)} ${k.slice(0,2).map(x=>`${esc(x)} ${c(a[x])}`).join(" ")}`}}}
const FILTERS=["tutti","in corso","in coda","fermo","fatto"];
$("filters").innerHTML=FILTERS.map(f=>`<button data-f="${f}" class="${f==filt?"on":""}">${f}</button>`).join("");
$("filters").onclick=e=>{if(!e.target.dataset.f)return;filt=e.target.dataset.f;
  [...$("filters").children].forEach(b=>b.classList.toggle("on",b.dataset.f==filt));renderList()};
document.querySelector(".tabs").onclick=e=>{if(!e.target.dataset.t)return;tab=e.target.dataset.t;
  [...document.querySelectorAll(".tabs button")].forEach(b=>b.classList.toggle("on",b.dataset.t==tab));renderSide()};
const PRIO={2:"alta",1:"normale",0:"bassa"};
function execOptions(cur){const o=[["auto","automatico (modelli API)"]];
  Object.entries(cli).forEach(([k,v])=>{if(v.enabled&&v.path)o.push(["cli:"+k,v.label+" (abbonamento)"])});
  apim.forEach(m=>o.push([m,m]));if(cur&&!o.find(x=>x[0]==cur))o.push([cur,cur]);
  return o.map(([v,t])=>`<option value="${esc(v)}" ${v==cur?"selected":""}>${esc(t)}</option>`).join("")}
function renderList(){
  const q=$("q").value.toLowerCase();
  const l=jobs.filter(j=>(filt=="tutti"||j.state==filt)&&(!q||(j.num+" "+j.title).toLowerCase().includes(q)))
    .sort((a,b)=>(a.state=="in coda"&&b.state=="in coda"&&b.prio!=a.prio)?b.prio-a.prio:b.num-a.num);
  $("list").innerHTML=l.map(j=>{const top=Object.entries(j.models).sort((a,b)=>b[1]-a[1])[0];
    const v=j.discarded?" · scartato":j.kind?` · ${j.kind.toLowerCase()}`:"";
    const pr=j.prio==2?`<span class="prio">alta</span>`:j.prio==0?`<span class="prio low">bassa</span>`:"";
    return `<div class="item ${j.num==sel?"sel":""}" data-n="${j.num}"><div class="dot ${j.state.replace(" ","-")}"></div>
    <div class="tw"><div class="t">${j.num} · ${esc(j.title.replace(/^Compito \d+\s*[—-]\s*/,""))}</div>
    <div class="m">${pr}${top?mi(top[0],1):""}<span>${j.state}${v} · ${ago(j.end)}</span></div></div></div>`}).join("")
    ||`<div class="m" style="padding:12px">Nessun compito</div>`;
}
function showList(){document.body.classList.remove("pick");if(phone())window.scrollTo(0,0)}
$("list").onclick=e=>{const it=e.target.closest(".item");if(!it)return;sel=+it.dataset.n;jump=true;det=null;
  toggleAna(false);document.body.classList.add("pick");if(phone())window.scrollTo(0,0);renderList();loadDetail()};
function badge(s){const c=s=="fatto"?"ok":s=="fermo"?"bad":s=="in corso"?"run":"";return `<span class="badge ${c}">${s}</span>`}
function renderHead(){const s=det.summary;
  $("head").innerHTML=`<button class="btn2 back" onclick="showList()">← Compiti</button>
  <h2>${esc(s.title)}</h2><div class="meta">${badge(s.state)}${s.verdict?`<span class="badge ${s.kind=="SCARTATO"?"bad":s.kind?"ok":""}">${esc(s.verdict.replace("VERDETTO: ",""))}</span>`:""}
  <span>${s.steps} passi · ${fmt(s.tokens)} token · ${dur(s.start,s.end)} · ${ago(s.end)}</span>
  <label>priorità <select id="hp">${[2,1,0].map(p=>`<option value="${p}" ${p==s.prio?"selected":""}>${PRIO[p]}</option>`).join("")}</select></label>
  <label>esegue <select id="he">${execOptions(s.exec)}</select></label></div>`;
  $("hp").onchange=async e=>{const r=await post("api/task",{num:s.num,prio:+e.target.value});toast(r.ok?"Priorità salvata":r.d.error);loadJobs()};
  $("he").onchange=async e=>{const r=await post("api/task",{num:s.num,exec:e.target.value});toast(r.ok?"Esecutore salvato: vale alla prossima esecuzione":r.d.error)}}
function renderConv(){
  const c=$("conv");const atBottom=c.scrollHeight-c.scrollTop-c.clientHeight<80;
  const open=new Set([...c.querySelectorAll("details[open]")].map(d=>d.dataset.k));
  let h=`<div class="msg"><div class="who">📝 compito</div><div class="bubble task md">${md(det.text)}</div></div>`;
  det.events.forEach((e,i)=>{
    const rv=e.review?" review":"";
    if(e.msg){const m=e.picked||e.model||"modello";
      const who=`${mi(m)}<span>${esc(m)}${e.usage?` · ${fmt(e.usage.total_tokens)} token`:""}${e.t?` · ${new Date(e.t*1000).toLocaleTimeString("it")}`:""}${e.review?" · revisione":""}</span>`;
      const txt=(e.msg.content||"").trim();
      if(txt)h+=`<div class="msg"><div class="who">${who}</div><div class="bubble md${rv}">${md(txt)}</div></div>`;
      else h+=`<div class="msg" style="margin-bottom:4px"><div class="who">${who}</div></div>`;}
    else if(e.tool){h+=`<div class="act"><details data-k="${i}" ${open.has(String(i))?"open":""}><summary>${words(e.tool,e.args)}${e.review?" · revisione":""}</summary><pre>${esc(e.result)}</pre></details></div>`}
    else if(e.nudge){h+=`<div class="note">il runner dice: ${esc(e.nudge)}</div>`}
  });
  c.innerHTML=h;if(!phone()&&(jump||atBottom)){c.scrollTop=c.scrollHeight}jump=false;
}
function renderSide(){
  if(!det){$("side").innerHTML="";return}const s=det.summary;let h="";
  if(tab=="info"){h=`<div class="stats"><div class="stat"><b>${s.state}</b><span>stato</span></div>
    <div class="stat"><b>${s.steps}</b><span>passi</span></div><div class="stat"><b>${fmt(s.tokens)}</b><span>token</span></div>
    <div class="stat"><b>${dur(s.start,s.end)}</b><span>durata</span></div></div>
    <h4>Modelli</h4>${Object.entries(s.models).sort((a,b)=>b[1]-a[1]).map(([m,n])=>`<div style="display:flex;gap:6px;align-items:center;margin:3px 0">${mi(m,1)}${esc(m)} <span style="color:var(--dim)">× ${n}</span></div>`).join("")||"—"}
    <h4>Inizio / fine</h4><div>${s.start?new Date(s.start*1000).toLocaleString("it"):"—"}<br>${s.end?new Date(s.end*1000).toLocaleString("it"):"—"}</div>
    <h4>Descrizione</h4><div class="md">${md(det.text)}</div>`}
  else if(tab=="rep"){h=det.reports.map(r=>`<h4>${esc(r.path)} ${r.discarded?'<span class="badge bad">scartato</span>':r.exists?'<span class="badge ok">presente</span>':'<span class="badge">mancante</span>'}</h4><div class="md">${r.text?md(r.text):"(vuoto)"}</div>`).join("<hr>")||"Nessun report atteso"}
  else if(tab=="rev"){const r=det.review;h=r.verdict?`<h4>${esc(r.verdict)}</h4><div class="md">${r.text?md(r.text.split("\n").slice(1).join("\n")):"Revisione passata al giudice: la fa al prossimo controllo."}</div>`:"Nessuna revisione (i compiti prima della revisione automatica non ne hanno)."}
  else{h=`<div class="md"><pre><code>${esc(det.out||"(vuoto)")}</code></pre></div>`}
  $("side").innerHTML=h;
}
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
  let h=`<button class="btn2 back" onclick="toggleAna(false)">← Compiti</button><h2 style="margin-top:0">Analytics dei modelli</h2>
  <div class="cards"><div class="card"><b>${M.length}</b><span>modelli usati</span></div><div class="card"><b>${fmt(tot)}</b><span>token in tutto</span></div>
  <div class="card"><b>${fmt(steps)}</b><span>passi</span></div><div class="card"><b>${jobs.length}</b><span>compiti</span></div>
  <div class="card"><b>${best?mi(best.model,1)+esc(best.model.replace(/^.*\//,"").slice(0,16)):"—"}</b><span>migliore per qualità</span></div></div>
  <h3>Classifica</h3><div style="overflow-x:auto"><table class="rank"><tr>
  <th>#</th><th>modello</th>${th("quality","qualità")}${th("tasks","compiti")}${th("steps","passi")}${th("tokens","token")}${th("tok_per_step","token/passo")}${th("scart","OK / corr. / scart.")}</tr>`;
  rows.forEach((m,i)=>{const q=m.quality==null?"—":Math.round(m.quality*100)+"%";
    const qc=m.quality==null?"":m.quality>=.7?"var(--ok)":m.quality>=.4?"var(--run)":"var(--bad)";
    h+=`<tr><td>${i+1}</td><td><span style="display:inline-flex;gap:6px;align-items:center">${mi(m.model)}${esc(m.model)}</span></td>
    <td style="min-width:120px"><b style="color:${qc}">${q}</b>${m.quality==null?"":bar(m.quality,1,qc)}<small style="color:var(--dim)">${m.judged?`${m.judged} giudicati`:"mai giudicato"}</small></td>
    <td>${m.tasks}</td><td style="min-width:90px">${m.steps}${bar(m.steps,ms)}</td><td style="min-width:90px">${fmt(m.tokens)}${bar(m.tokens,mt,"#8b5cf6")}</td>
    <td>${fmt(m.tok_per_step)}</td><td style="white-space:nowrap"><span style="color:var(--ok)">${m.OK}</span> / <span style="color:var(--run)">${m.CORRETTO}</span> / <span style="color:var(--bad)">${m.SCARTATO}</span></td></tr>`});
  h+=`</table></div><div class="hint" style="margin:0 0 18px;max-width:none">Qualità = media dei verdetti delle revisioni (OK 100%, corretto 60%, scartato 0%), divisa tra i modelli di ogni compito in base ai passi fatti. Tocca le colonne per ordinare.</div>
  <h3>Token per giorno</h3><div class="chart">${days.map(d=>`<div style="height:${100*d[1]/md2}%"><span>${fmt(d[1])}</span></div>`).join("")}</div>
  <div class="xl">${days.map(d=>`<span>${d[0].slice(5)}</span>`).join("")}</div>`;
  if(g.repo){h+=`<h3>Progetto: ${esc(g.name)}</h3><div class="git"><div>ramo <code>${esc(g.branch||"?")}</code> · ${g.commits} commit · ${g.dirty?`<span style="color:var(--run)">${g.dirty} file modificati</span>`:"pulito"}${g.remote?` · ${esc(g.remote)}`:""}</div>
    <ul>${g.log.map(c=>`<li><code>${esc(c.hash)}</code> ${esc(c.subject)} <span style="color:var(--dim)">· ${esc(c.author)} · ${ago(c.t)}</span></li>`).join("")}</ul></div>`}
  else h+=`<h3>Progetto</h3><div style="color:var(--dim)">${esc(g.dir)}: non è un repository git</div>`;
  $("ana").innerHTML=h;
  $("ana").querySelectorAll("th[data-s]").forEach(t=>t.onclick=()=>{anaSort=t.dataset.s;renderAna()})}
function toggleAna(on){document.body.classList.toggle("ana",on);$("anab").classList.toggle("on",on);if(on){loadAna();if(phone())window.scrollTo(0,0)}}
$("anab").onclick=()=>toggleAna(!document.body.classList.contains("ana"));
/* settings */
function applyConf(){document.documentElement.dataset.theme=conf.theme||"dark";$("ttl").textContent=conf.title||"Agent Dashboard";
  document.title=conf.title||"Agent Dashboard";clearInterval(timer);timer=setInterval(()=>{loadJobs();loadDetail()},1000*(conf.refresh_s||3))}
async function loadConf(){try{const d=await fetch("api/settings").then(r=>r.json());conf=d.settings;cli=d.cli;apim=d.models;
  $("s_keyhint").textContent=d.key.available?(d.key.hint?`(attuale ${d.key.hint})`:"(nessuna)"):"(keyring non disponibile)";
  applyConf();const g=d.git;$("proj").innerHTML=g.repo?`📂 ${esc(g.name)} · <code>${esc(g.branch||"")}</code> · ${g.dirty?g.dirty+" modificati":"pulito"}`:"";}catch(e){applyConf()}}
$("setb").onclick=()=>{$("s_title").value=conf.title||"";$("s_refresh").value=conf.refresh_s||3;$("s_theme").value=conf.theme||"dark";$("s_wd").value=conf.workdir||"";
  const opts=[["","nessuno (la revisione aspetta il prossimo controllo)"]];Object.entries(cli).forEach(([k,v])=>opts.push(["cli:"+k,v.label+(v.path?"":" — non installata")]));apim.forEach(m=>opts.push([m,m]));
  $("s_judge").innerHTML=opts.map(([v,t])=>`<option value="${esc(v)}" ${v==(conf.judge||"")?"selected":""}>${esc(t)}</option>`).join("");
  $("s_cli").innerHTML=Object.entries(cli).map(([k,v])=>`<div class="clirow">${mi(k)}<div class="ci">${esc(v.label)}<small>${v.path?esc(v.path)+(v.version?" · "+esc(v.version):""):"non trovata nel PATH"}</small></div>
    <input type="text" data-cmd="${k}" value="${esc(v.cmd)}" title="comando"><label><input type="checkbox" data-en="${k}" ${v.enabled?"checked":""}>attiva</label></div>`).join("");
  $("s_key").value="";$("sdlg").showModal()};
$("fs").onsubmit=async e=>{if(e.submitter&&e.submitter.value!="ok")return;e.preventDefault();
  const c={};document.querySelectorAll("[data-en]").forEach(x=>{c[x.dataset.en]=Object.assign(c[x.dataset.en]||{},{enabled:x.checked})});
  document.querySelectorAll("[data-cmd]").forEach(x=>{c[x.dataset.cmd]=Object.assign(c[x.dataset.cmd]||{},{cmd:x.value})});
  const r=await post("api/settings",{title:$("s_title").value,refresh_s:+$("s_refresh").value,theme:$("s_theme").value,judge:$("s_judge").value,workdir:$("s_wd").value,cli:c,api_key:$("s_key").value});
  if(!r.ok){toast(r.d.error);return}$("sdlg").close();toast("Impostazioni salvate");loadConf()};
function openNew(){$("ne").innerHTML=execOptions("auto");$("dlg").showModal()}
async function loadJobs(){try{const r=await fetch("api/jobs");const d=await r.json();jobs=d.jobs;
  $("top").textContent=`${jobs.length} compiti · ${d.running} in corso · ${d.queued} in coda · ${fmt(d.tpm)} token/min · coda ${d.queue?"attiva":"ferma"}`;
  renderList()}catch(e){$("top").textContent="server non raggiungibile"}}
async function loadDetail(){if(sel==null||document.body.classList.contains("ana"))return;try{const r=await fetch("api/job/"+sel);if(!r.ok)return;det=await r.json();
  $("sendb").disabled=false;const a=document.activeElement;if(!(a&&a.tagName=="SELECT"))renderHead();renderConv();renderSide()}catch(e){}}
$("fc").onsubmit=async e=>{e.preventDefault();const t=$("corr").value.trim();if(!t||sel==null)return;
  const r=await post("api/correct",{num:sel,text:t});$("corr").value="";toast("Correzione inviata: "+(r.d.result||r.d.error));loadJobs();loadDetail()};
$("corr").onkeydown=e=>{if(e.key=="Enter"&&(e.ctrlKey||e.metaKey))$("fc").requestSubmit()};
$("fn").onsubmit=async e=>{if(e.submitter&&e.submitter.value!="ok")return;e.preventDefault();
  const r=await post("api/new",{title:$("nt").value,body:$("nb").value,prio:+$("np").value,exec:$("ne").value});
  if(!r.ok){toast(r.d.error);return}$("dlg").close();$("nt").value=$("nb").value="";toast(`Compito ${r.d.num} creato: ${r.d.result}`);
  await loadJobs();sel=r.d.num;jump=true;document.body.classList.add("pick");renderList();loadDetail()};
loadConf().then(loadJobs);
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

    def do_GET(self):
        path = self.path.split("?", 1)[0]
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
        if path == "/api/analytics":
            return self.js(200, analytics())
        if path == "/api/git":
            return self.js(200, git_info())
        if path == "/api/settings":
            return self.js(200, {"settings": settings(), "cli": cli_status(), "models": api_models(),
                                 "key": key_hint(), "git": git_info()})
        self.js(404, {"error": "not found"})

    def do_POST(self):
        local = self.client_address[0] in ("127.0.0.1", "::1")
        if not local and (not PIN or self.headers.get("X-Pin", "") != PIN):
            return self.js(403, {"error": "pin" if PIN else "da altri dispositivi si può solo guardare"})
        # same-origin only: the page's own fetch, not another site in the browser
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if origin and host and not origin.endswith("//" + host):
            return self.js(403, {"error": "origin"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(min(n, 200000)) or b"{}")
        except ValueError:
            return self.js(400, {"error": "bad json"})
        try:
            if self.path == "/api/new":
                title, text = str(body.get("title", "")).strip(), str(body.get("body", "")).strip()
                if not title or not text:
                    return self.js(400, {"error": "servono titolo e istruzioni"})
                num, res = new_task(title, text, int(body.get("prio", 1)), str(body.get("exec", "auto")))
                return self.js(200, {"num": num, "result": res})
            if self.path == "/api/correct":
                text = str(body.get("text", "")).strip()
                if not text:
                    return self.js(400, {"error": "testo vuoto"})
                return self.js(200, {"result": correct(int(body.get("num", -1)), text)})
            if self.path == "/api/task":
                set_task(int(body["num"]), body.get("prio"), body.get("exec"))
                return self.js(200, {"result": "ok"})
            if self.path == "/api/settings":
                return self.js(200, {"settings": save_settings(body)})
        except (KeyError, ValueError, TypeError) as e:
            return self.js(400, {"error": f"richiesta non valida: {e}"})
        self.js(404, {"error": "not found"})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"http://{HOST}:{port}", flush=True)
    ThreadingHTTPServer((HOST, port), H).serve_forever()
