#!/usr/bin/env python3
"""Pick the team of API models for one task (called by queue.sh).

  team.py DATA_DIR  ->  prints one line:
    team m1,m2,...   a team made of free models: the queue starts agent.py with AGENT_TEAM
    busy             models exist but they are all in other running tasks' teams: wait
    nomodels         no API model is available at all: pause API work (the queue may use a CLI)

Team shape: settings "team" {"frontier": 1, "large": 2, "small": 1} (default). Model classes:
settings "model_tiers" {"<model>": "frontier|large|small"} over the defaults below; within a
class the dashboard's model priority decides the order. A class that is short is filled from the
others (higher class first), so a team is always the full size or not formed at all.
Available models: the dashboard's /api/models (FreeLLMAPI ready catalog). Busy models: the
AGENT_TEAM of every agent.py running on this PC.
"""
import glob
import json
import os
import sys
import urllib.request

G = sys.argv[1]
DEFAULT_TIERS = {
    "qwen3.8-max": "frontier", "gemini-3.8-flash": "frontier", "deepseek-v4-flash": "frontier",
    "gpt-oss-120b": "large", "gemini-3.7-flash": "large", "qwen3.8-flash-next": "large",
    "qwen3.8-27b": "small", "agnes-2.5-flash": "small", "qwen3.8-omni-flash": "small",
}
ORDER = ("frontier", "large", "small")


def load(p, default):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def available():
    try:
        m = json.load(urllib.request.urlopen("http://127.0.0.1:8765/api/models", timeout=5))["models"]
        return [x["id"] for x in m if x.get("kind") == "API" and x.get("state") == "disponibile"]
    except Exception:
        return None	# dashboard down: do not decide on a guess


def busy():
    out = set()
    for env in glob.glob("/proc/[0-9]*/environ"):
        try:
            with open(env.replace("environ", "cmdline"), "rb") as f:
                if not any(a.endswith(b"agent.py") for a in f.read().split(b"\0")):
                    continue
            with open(env, "rb") as f:
                for kv in f.read().split(b"\0"):
                    if kv.startswith(b"AGENT_TEAM="):
                        out.update(x for x in kv[11:].decode(errors="replace").split(",") if x)
        except OSError:
            continue
    return out


def main():
    s = load(os.path.join(G, "settings.json"), {})
    shape = {k: int(v) for k, v in (s.get("team") or {"frontier": 1, "large": 2, "small": 1}).items() if k in ORDER}
    size = sum(shape.values()) or 4
    tiers = {**DEFAULT_TIERS, **(s.get("model_tiers") or {})}
    prio = s.get("model_priority") or []
    avail = available()
    if avail is None:
        print("busy")
        return
    if not avail:
        print("nomodels")
        return
    rank = lambda m: (prio.index(m) if m in prio else len(prio), m)
    free = sorted((m for m in avail if m not in busy()), key=rank)
    codex_team = bool(s.get("codex_in_team", False))
    if codex_team:
        limits = load(os.path.join(G, "cli-limits.json"), {})
        quota = load(os.path.join(G, "cli-quota.json"), {})
        import time
        q = quota.get("codex", {})
        at_limit = any(float(w.get("pct", 0)) >= 100 for w in q.get("windows", [])) and time.time() - float(q.get("at", 0)) < 1800
        if float(limits.get("cli:codex", 0)) > time.time() or at_limit:
            codex_team = False
        else:
            codex_team = True
    team = []
    for t in ORDER:
        team += [m for m in free if tiers.get(m, "large") == t and m not in team][:shape.get(t, 0)]
    for t in ORDER:	# fill a short class from the others, higher class first
        team += [m for m in free if tiers.get(m, "large") == t and m not in team][:size - len(team)]
    if codex_team and len(team) >= size:
        team.append("cli:codex")
    print("team " + ",".join(team) if len(team) >= size else "busy")


if __name__ == "__main__":
    main()
