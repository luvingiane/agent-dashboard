#!/usr/bin/env python3
"""Small SSH stdio worker. Accepts one bounded JSON job per invocation."""
import glob
import json
import os
import re
import shutil
import subprocess
import sys

MAX_INPUT = 200_000
MAX_OUTPUT = 100_000
MAX_PROMPT = 60_000
MAX_REPORT = 300_000	# report.md and the patch files returned by a scratch run
MAX_FILES = 8
ALLOWED = {"claude": ["claude", "-p", "--output-format", "stream-json"],
           "vibe": ["vibe", "-p", "--output", "streaming"],
           "codex": ["codex", "exec", "--json"],
           "gemini": ["gemini", "-p"]}


MAX_PROGRESS = 4000	# progress lines per job (the log stays readable)
_progress_sent = 0


def _emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _summ(line):
    """One output line of a CLI -> a short progress text ("" = skip). vibe
    --output streaming and claude/codex stream-json are JSON lines; the
    interesting ones are tool runs ("effect"), reasoning and assistant text."""
    line = line.strip()
    if not line:
        return ""
    if not line.startswith("{"):
        return line[:200]
    try:
        d = json.loads(line)
    except ValueError:
        return line[:200]
    if not isinstance(d, dict):
        return ""
    t = d.get("type")
    if t == "effect":
        disp = (d.get("detail") or {}).get("display") or {}
        st = (d.get("state") or {}).get("status", "")
        return ("%s [%s]" % (disp.get("summary") or d.get("title") or "strumento", st))[:240]
    if t == "reasoning":
        return "pensa: " + str(d.get("text", ""))[:800].replace("\n", " ")
    if t == "message":
        if d.get("role") != "assistant":
            return ""
        c = d.get("content")
        txt = "".join(x.get("text", "") for x in c if isinstance(x, dict)) if isinstance(c, list) else str(c)
        return "risposta: " + txt[:700].replace("\n", " ")
    for k in ("message", "text", "msg"):
        if isinstance(d.get(k), str) and d[k].strip():
            return ("%s: %s" % (t or k, d[k]))[:200].replace("\n", " ")
    return (str(t) if t else "")[:80]


def _run_stream(cmd, env, timeout, stdin_text=None):
    """Like subprocess.run(capture_output) but tells the server, line by line,
    what the CLI is doing ({"progress": ...} JSON lines before the final
    result), plus a heartbeat every 30 s of silence so the queue's watchdog
    does not take a quiet-but-working CLI for dead."""
    global _progress_sent
    import queue
    import threading
    import time
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         errors="replace", env=env)
    if stdin_text is not None:
        def feed():
            try:
                p.stdin.write(stdin_text)
                p.stdin.close()
            except OSError:
                pass
        threading.Thread(target=feed, daemon=True).start()
    q = queue.Queue()

    def reader():
        for ln in p.stdout:
            q.put(ln)
        q.put(None)
    threading.Thread(target=reader, daemon=True).start()
    t0 = last = time.time()
    events, tail, size = 0, [], 0
    while True:
        try:
            ln = q.get(timeout=5)
        except queue.Empty:
            now = time.time()
            if now - t0 > timeout:
                p.kill()
                return 124, "timeout dopo %d s" % timeout
            if now - last >= 30:
                _emit({"progress": "vivo da %d min, %d eventi finora" % ((now - t0) // 60, events)})
                last = now
            continue
        if ln is None:
            break
        events += 1
        tail.append(ln)
        size += len(ln)
        while size > MAX_OUTPUT * 2 and len(tail) > 1:
            size -= len(tail.pop(0))
        s = _summ(ln)
        if s and _progress_sent < MAX_PROGRESS:
            _progress_sent += 1
            _emit({"progress": s})
            last = time.time()
        if time.time() - t0 > timeout:
            p.kill()
            return 124, "timeout dopo %d s" % timeout
    return p.wait(), "".join(tail)[-MAX_OUTPUT:]


def client_cfg(name, default=""):
    try:
        with open(os.path.expanduser(os.path.join("~/.config/agent-dashboard", name))) as f:
            return f.read()
    except OSError:
        return default


def remap(path):
    """Map the server-side work path onto this client (path-map file,
    one container=client pair per line), e.g. /workspace=/home/user/projects."""
    for line in client_cfg("path-map").splitlines():
        if "=" in line:
            src, dst = line.split("=", 1)
            if str(path or "").startswith(src.strip()):
                return str(path).replace(src.strip(), dst.strip(), 1)
    return path


def allowed(path):
    p = os.path.realpath(os.path.expanduser(str(remap(path) or "")))
    configured = os.environ.get("AGENT_REMOTE_ROOTS", "") or client_cfg("remote-roots")
    if not configured:
        try:
            with open(os.environ.get("AGENT_REMOTE_ROOTS_FILE", "/etc/agent-dashboard/remote-roots")) as f:
                configured = f.read()
        except OSError:
            pass
    roots = [os.path.realpath(os.path.expanduser(x)) for x in configured.split(os.pathsep) if x]
    return p if os.path.isdir(p) and any(p == r or p.startswith(r + os.sep) for r in roots) else None


def run_scratch(name, repo, model, prompt, env, timeout, net, stream=False):
    """Any allowed CLI with a write sandbox in its own scratch folder
    (~/.cache/agent-dashboard/runs/<name>). The repo is only read (codex has its
    own write sandbox; for the other CLIs bwrap makes the repo read-only and runs
    them inside the scratch folder); the report and the *.patch files they leave
    there are returned to the server, which stores them. Private folders (and the
    repo's backup/ and keys/) are hidden from the CLI by bwrap."""
    if model not in ALLOWED:
        raise ValueError("modello non consentito")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", str(name)):
        raise ValueError("nome della cartella di lavoro non valido")
    if not shutil.which("bwrap"):
        raise ValueError("bwrap manca: niente sandbox, non parte")
    out = os.path.join(os.path.expanduser("~/.cache/agent-dashboard/runs"), name)
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    last = os.path.join(out, ".last.md")
    prompt = prompt.replace("{REPO}", repo).replace("{OUT}", out)
    home = os.path.expanduser("~")
    hide = []
    for d in (os.path.join(home, x) for x in (".ssh", ".gnupg", ".config/agent-keys", ".local/share/keyrings", ".claude")):
        if os.path.isdir(d) and os.access(d, os.R_OK): hide += ["--tmpfs", d]
    # as the unprivileged `agent` user these are already closed by ACL (not readable): nothing to hide,
    # and bwrap cannot make mount points under another user's home
    for d in (os.path.join(repo, "backup"), os.path.join(repo, "backups"), os.path.join(repo, "keys")):
        if os.path.isdir(d) and os.access(d, os.R_OK): hide += ["--tmpfs", d]
    cmd = ["bwrap", "--dev-bind", "/", "/"]
    if model != "codex":
        if os.access(repo, os.W_OK):	# not writable for this user anyway (the agent user): no bind needed
            cmd += ["--ro-bind", repo, repo]
        if not net:
            cmd += ["--unshare-net"]
    cmd += hide
    if model != "codex":
        cmd += ["--chdir", out]
    cmd += ["--"]
    if model == "codex":
        cmd += ["codex", "exec", "--skip-git-repo-check", "-s", "workspace-write",
                "-c", "sandbox_workspace_write.network_access=%s" % ("true" if net else "false"),
                "-C", out, "-o", last]
        run_kw = {"input": prompt}
    else:
        # claude -p takes the prompt as its value; vibe/gemini -p read it from stdin
        if model == "claude":
            cmd += ALLOWED[model] + [prompt]
            run_kw = {}
        else:
            cmd += ALLOWED[model]
            if model == "vibe":
                # headless vibe cannot ask: without these its approval callback
                # denies every path outside the scratch cwd (the repo included).
                # The bwrap above is the sandbox: repo read-only, secrets hidden.
                cmd += ["--auto-approve", "--add-dir", repo, "--time-limit", str(max(60, timeout - 60)),
                        "--output-dir", os.path.join(out, ".vibe")]
            run_kw = {"input": prompt}
    try:
        if stream:
            code, tail = _run_stream(cmd, env, timeout, run_kw.get("input"))
        else:
            p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout, **run_kw)
            code, tail = p.returncode, (p.stdout + p.stderr)
    except subprocess.TimeoutExpired as e:
        code, tail = 124, "timeout dopo %d s" % timeout
    usage = {}
    if model == "vibe":
        # vibe writes export.json on exit (--output-dir): tokens, cost, steps, model
        try:
            with open(os.path.join(out, ".vibe", "export.json")) as fx:
                ex = json.load(fx)
            u = ex.get("usage") or {}
            usage = {"total_tokens": int(u.get("total_tokens") or 0), "input_tokens": int(u.get("input_tokens") or 0),
                     "output_tokens": int(u.get("output_tokens") or 0), "cached_input_tokens": int(u.get("cached_input_tokens") or 0),
                     "cost_usd": ex.get("cost_usd"), "steps": ex.get("steps"), "outcome": ex.get("outcome"),
                     "model": (ex.get("config") or {}).get("active_model")}
        except (OSError, ValueError):
            pass
    try:
        text = open(last, errors="replace").read()
    except OSError:
        text = tail[-6000:]
    files, used = {}, 0
    names = ["report.md"] + sorted(os.path.basename(f) for f in glob.glob(os.path.join(out, "*.patch")))
    for fn in names[:MAX_FILES]:
        try:
            data = open(os.path.join(out, fn), errors="replace").read()
        except OSError:
            continue
        if used + len(data) > MAX_REPORT: break
        files[fn] = data; used += len(data)
    return {"exit": code, "text": text[-MAX_OUTPUT:], "files": files, "usage": usage}


def _scrub(obj):
    """Drop account identifiers (e-mail etc.) from codexbar output: only plan
    (loginMethod), windows, resets and pace are kept."""
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items()
                if k not in ("accountEmail", "identity", "email", "userEmail")}
    if isinstance(obj, list):
        return [_scrub(x) for x in obj]
    return obj


def _quota(env):
    """Plan quotas living on this client: each provider's codexbar usage list
    (the dashboard consumes the first element, scrubbed of account identifiers)
    plus the vibe helper's codexbar-shaped output."""
    quota = {}
    exe = shutil.which("codexbar", path=env["PATH"])
    if exe:
        for name in ("codex", "claude", "gemini"):
            try:
                p = subprocess.run([exe, "usage", "--provider", name, "--json"],
                                   capture_output=True, text=True, env=env, timeout=60)
                arr = json.loads(p.stdout)
                if isinstance(arr, list) and arr:
                    quota[name] = _scrub(arr[0])
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
    helper = os.path.expanduser("~/agent-dashboard/vibe-quota.py")
    if os.path.exists(helper):
        try:
            p = subprocess.run(["python3", helper], capture_output=True, text=True,
                               env=env, timeout=60)
            arr = json.loads(p.stdout)
            if isinstance(arr, list) and arr:
                quota["vibe"] = _scrub(arr[0])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return quota


def _status(env):
    """Which subscription CLIs are installed on this client, how many of their
    processes are running right now (sessions), and the plan quotas. Secret-free:
    no keys, no e-mail, only versions, counts and codexbar loginMethod."""
    import getpass
    clis = {}
    me = os.getpid()
    for name in ("claude", "codex", "gemini", "vibe"):
        p = shutil.which(name, path=env["PATH"])
        ver = ""
        if p:
            try:
                ver = (subprocess.run([p, "--version"], capture_output=True, text=True,
                                      timeout=5).stdout.strip().splitlines() or ["?"])[0][:60]
            except (OSError, subprocess.SubprocessError):
                ver = "?"
        sessions = 0
        for c in glob.glob("/proc/[0-9]*/cmdline"):
            try:
                pid = int(c.split("/")[2])
                if pid == me:
                    continue
                args = open(c, "rb").read().split(b"\0")
            except (OSError, ValueError):
                continue
            if args and os.path.basename(args[0].decode(errors="replace")) == name:
                sessions += 1
        clis[name] = {"path": p or "", "version": ver, "sessions": sessions}
    # no quotas here: the dashboard reads them via op=quota (codexbar is slow);
    # status stays fast so the settings panel does not wait on it
    return {"exit": 0, "host": os.uname().nodename, "user": getpass.getuser(),
            "clis": clis,
            "vibe_quota_file": os.path.exists(os.path.expanduser("~/.config/vibe/quota.json"))}


def main():
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise ValueError("job troppo grande")
    job = json.loads(raw or b"{}")
    op = job.get("op")
    if op == "ping":
        result = {"ok": True, "worker": os.uname().nodename}
    elif op == "quota":
        # plan quotas live on the client (codexbar is desktop-only): return each
        # provider's codexbar list (first element used by _read_plan_quota) so the
        # docker-hosted dashboard can show chat-claude-mistral usage too.
        env = dict(os.environ)
        env["PATH"] = env.get("PATH", "") + ":" + os.path.expanduser("~/.local/bin")
        result = {"exit": 0, "quota": _quota(env)}
    elif op == "status":
        env = dict(os.environ)
        env["PATH"] = env.get("PATH", "") + ":" + os.path.expanduser("~/.local/bin")
        result = _status(env)
    elif op == "git-status":
        cwd = allowed(job.get("cwd"))
        if not cwd: raise ValueError("cwd fuori dalle radici remote")
        p = subprocess.run(["git", "-C", cwd, "status", "--short", "--branch"],
                           capture_output=True, text=True, timeout=15)
        result = {"exit": p.returncode, "text": (p.stdout + p.stderr)[:MAX_OUTPUT]}
    elif op == "cli":
        cwd = allowed(job.get("cwd")); model = job.get("model"); prompt = job.get("prompt")
        if not cwd: raise ValueError("cwd fuori dalle radici remote")
        env = dict(os.environ)
        env["PATH"] = env.get("PATH", "") + ":" + os.path.expanduser("~/.local/bin")
        if model not in ALLOWED: raise ValueError("esecutore non consentito")
        if not isinstance(prompt, str) or not prompt or len(prompt) > MAX_PROMPT: raise ValueError("prompt non valido")
        timeout = max(5, min(7200, int(job.get("timeout", 300))))
        if job.get("scratch"):
            # scratch for every CLI: repo read-only, report/patch returned to the
            # server (otherwise the task would end rc=0 without any FATTO and the
            # watchdog would relaunch it forever)
            result = run_scratch(job["scratch"], cwd, model, prompt, env, timeout, bool(job.get("net")),
                                 bool(job.get("stream")))
        else:
            p = subprocess.run(ALLOWED[model], cwd=cwd, input=prompt, capture_output=True,
                               text=True, env=env, timeout=timeout)
            result = {"exit": p.returncode, "text": (p.stdout + p.stderr)[:MAX_OUTPUT]}
    else:
        raise ValueError("operazione non consentita")
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    try: main()
    except Exception as exc:
        sys.stdout.write(json.dumps({"error": str(exc)[:300]}, ensure_ascii=False) + "\n")
        sys.exit(1)
