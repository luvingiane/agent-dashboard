#!/usr/bin/env python3
"""Watchdog for the agent queue (task 228).

Called by queue.sh on every poll:
  watchdog.py DATA_DIR

A task is "stuck" when its agent.py/cli-run.sh process is alive but nothing
was written to logs/<task>.jsonl|.out for more than STALE seconds (running,
tok/min ~ 0, no end of work), or when the process died without a FATTO line
(the queue would not retry it in the same run because of its `tried` list).

For a stuck task the watchdog terminates the process (if alive) and appends
the task name to logs/.watchdog-restart; queue.sh reads that file and clears
the task's `tried` key, so the task is relaunched on the next pass.

A task is relaunched at most MAX times; after that it is parked:
logs/<task>.parked holds the timestamp and queue.sh skips the task while the
park is younger than PARK_TTL seconds. The owner's "Riprova" removes the
file (see dashboard.py /api/retry).
"""
import glob
import json
import os
import re
import signal
import sys
import time

G = os.path.abspath(sys.argv[1])
LOGS = os.path.join(G, "logs")
STATO = os.path.join(G, "STATO.md")
STALE = int(os.environ.get("WATCHDOG_STALE", "900"))
MAX = int(os.environ.get("WATCHDOG_MAX", "3"))
PARK_TTL = int(os.environ.get("WATCHDOG_PARK_TTL", "7200"))
RESTART_FILE = os.path.join(LOGS, ".watchdog-restart")
WDOG_FILE = os.path.join(LOGS, "watchdog.json")


def read(p):
    try:
        with open(p) as f:
            return f.read()
    except OSError:
        return ""


def load(p, default):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(p, data):
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def running():
    """{task name: pid} of the live agent.py / cli-run.sh processes."""
    out = {}
    for c in glob.glob("/proc/[0-9]*/cmdline"):
        pid = int(c.split("/")[2])
        try:
            with open(c, "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if any(a.endswith(b"agent.py") or a.endswith(b"cli-run.sh") for a in args):
            for a in args:
                if a.endswith(b".md") and b"/tasks/" in a:
                    out[os.path.basename(a.decode(errors="replace"))[:-3]] = pid
    return out


def last_activity(name):
    """Newest timestamp of the task's logs: last event 't' in the jsonl,
    else the mtime of .jsonl/.out, else None."""
    best = 0.0
    jf = os.path.join(LOGS, name + ".jsonl")
    if os.path.exists(jf):
        best = os.path.getmtime(jf)
        for line in read(jf).splitlines()[-200:]:
            try:
                t = float(json.loads(line).get("t") or 0)
                best = max(best, t)
            except ValueError:
                continue
    for ext in (".out",):
        p = os.path.join(LOGS, name + ext)
        if os.path.exists(p):
            best = max(best, os.path.getmtime(p))
    return best or None


def done_set():
    return {int(m) for m in re.findall(r"^\s*FATTO\s+(\d+)\s*$", read(STATO), re.M)}


def task_names():
    out = []
    for p in glob.glob(os.path.join(G, "tasks", "*.md")):
        m = re.match(r"(\d+)", os.path.basename(p))
        if m:
            out.append(os.path.basename(p)[:-3])
    return out


def log(msg):
    print("%s watchdog %s" % (time.strftime("%T"), msg), flush=True)


def cli_slot(models, name):
    """The subscription CLI slot a task is assigned to ("cli:vibe@host"), the
    queue runs one task per slot at a time; "" for API tasks."""
    m = models.get(str(int(re.match(r"(\d+)", name).group(1)))) or ""
    return ":".join(m.split(":")[:2]) if m.startswith("cli:") else ""


def waiting(name, alive, models):
    """A task without a process is not dead when the queue has not had the
    chance to start it: its slot is busy with another task (one task per CLI
    at a time), or it was just handed over from the API to a CLI (cli-run.sh
    ends with rc=3 "fallback API->CLI ... la coda lo rilancia lì") or paused
    because the SSH host was unreachable (rc 75). Counting those made a task
    that only waited its turn parked after 3 minutes."""
    slot = cli_slot(models, name)
    if slot and any(cli_slot(models, other) == slot for other in alive if other != name):
        return "aspetta il suo turno (%s occupato)" % slot
    tail = [l for l in read(os.path.join(LOGS, name + ".out"))[-1500:].splitlines() if l.strip()][-1:]
    if tail and ("fallback API->CLI" in tail[0] or "compito in pausa" in tail[0]):
        return "passato a una CLI / in pausa, lo rilancia la coda"
    return ""


def main():
    now = time.time()
    done = done_set()
    alive = running()
    models = load(os.path.join(G, "task-models.json"), {})
    wd = load(WDOG_FILE, {})
    restart = []
    for name in task_names():
        num = int(re.match(r"(\d+)", name).group(1))
        if num in done:
            continue
        park = os.path.join(LOGS, name + ".parked")
        if os.path.exists(park):
            try:
                ts = float(read(park).strip() or 0)
            except ValueError:
                ts = now
            if now - ts < PARK_TTL:
                continue	# parked: leave it alone
            os.remove(park)
            wd.pop(name, None)
            log("%s park scaduto, riparte" % name)
        la = last_activity(name)
        if name in alive:
            stuck = bool(la and now - la > STALE)
            why = "nessuna scrittura da %ds, pid %d" % (int(now - la), alive[name]) if stuck else ""
        else:
            # no process: if it ran before and has no FATTO, it is stuck too,
            # unless it is only waiting for the queue to start it
            wait_why = waiting(name, alive, models) if la else ""
            stuck = bool(la) and not wait_why
            why = "processo morto senza FATTO"
            if wait_why and now - float(wd.get(name + ".wlog", 0)) > 1800:
                wd[name + ".wlog"] = now
                log("%s non conteggiato: %s" % (name, wait_why))
        if stuck:
            n = int(wd.get(name, 0)) + 1
            wd[name] = n
            if n > MAX:
                with open(park, "w") as f:
                    f.write(str(now))
                log("%s parkata dopo %d riavvii (%s)" % (name, MAX, why))
                continue
            if name in alive:
                try:
                    os.kill(alive[name], signal.SIGTERM)
                except OSError:
                    pass
            restart.append(name)
            log("%s riavvio #%d (%s)" % (name, n, why))
        elif wd.get(name):
            wd[name] = 0	# progress: reset the counter
    save(WDOG_FILE, wd)
    if restart:
        tmp = RESTART_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write("\n".join(restart) + "\n")
        os.replace(tmp, RESTART_FILE)


if __name__ == "__main__":
    main()
