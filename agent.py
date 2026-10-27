#!/usr/bin/env python3
"""
agent.py: run one task with an LLM (any OpenAI-compatible chat API) as a
tool-using agent.

  agent.py <task.md> [--model auto] [--max-steps 25] [--no-review]

The task file is plain Markdown: what to do and which report to write (as a
backquoted path inside the data folder). Tools given to the model:
list_dir, read_file, grep, write_file, run.
- write_file only writes inside the data folder (AGENT_DATA)
- run executes a shell command inside bubblewrap: whole filesystem read-only
  except the data folder, private /tmp, no network, 120 s timeout.
When the model stops calling tools, the runner appends "FATTO <n>" to
<data>/STATO.md (n = number at the start of the task file name); a model
ranked above it then reviews the report (see review()).
Configuration (environment):
  AGENT_WORKDIR  folder the tasks are about (default: current folder)
  AGENT_DATA     data folder: tasks/, logs/, review/, STATO.md, reports
                 (default: $AGENT_WORKDIR/agents)
  AGENT_API_URL  chat completions URL (default http://127.0.0.1:8080/v1/chat/completions)
  AGENT_API_KEY  API key; else keyring.get_key("llm"), else ~/.config/agent-keys/llm.key
  AGENT_PROMPT   optional file with project notes added to the system prompt
                 (default: $AGENT_DATA/prompt.md if present)
"""
import json
import os
import re
import subprocess
import sys
import time
import argparse
import requests

HOME = os.path.expanduser("~")
ROOT = os.path.abspath(os.environ.get("AGENT_WORKDIR", os.getcwd()))
GEMINI = os.path.abspath(os.environ.get("AGENT_DATA", os.path.join(ROOT, "agents")))
API = os.environ.get("AGENT_API_URL", "http://127.0.0.1:8080/v1/chat/completions")
OUT_CAP = 2500

SYSTEM = f"""Agent. You work on the project in {ROOT}.
Rules:
- Read with the tools. Never invent values (addresses, hashes, lines, registers). Not found = "not found".
- Write only with write_file inside {GEMINI}/. run: read-only, no network.
- Report: short tables, file:line for every fact, facts kept apart from guesses.
- Small reads: targeted grep, read_file on a few lines.
- End: report written, then a 3-line summary without tools."""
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


def expand(p):
    return os.path.abspath(os.path.expanduser(p))


def cap(s):
    return s if len(s) <= OUT_CAP else s[:OUT_CAP] + f"\n[... troncato, {len(s)} caratteri]"


def tool_list_dir(path):
    p = expand(path)
    names = sorted(os.listdir(p))
    return "\n".join(n + ("/" if os.path.isdir(os.path.join(p, n)) else "") for n in names[:1000])


def tool_read_file(path, start=1, end=None):
    p = expand(path)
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
    p = expand(path)
    if not (p + "/").startswith(GEMINI + "/"):
        return f"RIFIUTATO: si scrive solo sotto {GEMINI}/"
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(content)
    WRITTEN.add(p)
    return f"scritto {p} ({len(content)} caratteri)"


def tool_run(cmd):
    bw = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
          "--tmpfs", "/tmp", "--bind", GEMINI, GEMINI, "--unshare-net",
          "--die-with-parent", "--chdir", GEMINI, "bash", "-c", cmd]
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
        "write_file": tool_write_file, "run": tool_run}

def compact(messages, keep=2, short=200):
    """Keep the last `keep` tool results whole; shorten older ones (small requests
    for low TPM limits). Assistant texts older than that are shortened too."""
    tool_idx = [i for i, m in enumerate(messages) if m["role"] == "tool"]
    for i in tool_idx[:-keep]:
        c = messages[i]["content"]
        if len(c) > short:
            messages[i]["content"] = c[:short] + f" [... {len(c)} caratteri, già letto]"
    for m in messages[2:-2 * keep]:
        if m["role"] == "assistant" and len(m.get("content") or "") > short:
            m["content"] = m["content"][:short] + " [...]"


# Token budget. Two limits, both over a sliding minute and shared by every
# agent process through one ledger file ("time tokens model" lines):
#  - the owner's cap on all agents together: TPM_LIMIT (AGENT_TPM_LIMIT, 0 = off)
#  - each model's own limit (tokens and requests per minute), from
#    model-limits.json next to this file, overridden by what the runner
#    learned from rate-limit errors (gemini/logs/model-limits.learned.json).
# With --model auto the runner picks the model itself: the first model of the
# preference list that the gateway reports ready, that supports tool calls and
# that has room right now. So the agents fill each model up to its limit and
# move on to the next one instead of waiting on a rate-limited router.
TPM_LIMIT = int(os.environ.get("AGENT_TPM_LIMIT", "30000"))
TPM_LEDGER = os.path.join(GEMINI, "logs", "tpm.ledger")
LIMITS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model-limits.json")
LEARNED_FILE = os.path.join(GEMINI, "logs", "model-limits.learned.json")
MODELS_CACHE = os.path.join(GEMINI, "logs", "models.cache.json")
MODELS_URL = API.replace("/chat/completions", "/models")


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
           "prefer": base.get("prefer", []), "models": dict(base.get("models", {}))}
    for mid, v in _json_load(LEARNED_FILE, {}).items():
        out["models"][mid] = {**out["models"].get(mid, {}), **v}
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


def _ledger_add(n, mid):
    with _locked(TPM_LEDGER) as f:
        now = time.time()
        _write(f, _rows(f, now) + [(now, n, mid)])


def _reserve(estimate, candidates, lim):
    """Atomically pick the first candidate with room (global cap, model's
    tokens and requests per minute, no cooldown) and book the request on it.
    Returns (model, 0) or (None, seconds to wait)."""
    with _locked(TPM_LEDGER) as f:
        now = time.time()
        rows = _rows(f, now)
        recent = [r for r in rows if now - r[0] < 60]
        used = sum(n for _, n, _ in rows)
        if TPM_LIMIT and rows and used + estimate > TPM_LIMIT:
            _write(f, rows)
            return None, max(1.0, min(60 * max(1.0, n / TPM_LIMIT) - (now - t)
                                      for t, n, _ in rows))
        waits = []
        for mid in candidates:
            ml = model_limit(lim, mid)
            if ml.get("until", 0) > now:
                waits.append(ml["until"] - now)
                continue
            mine = [(t, n) for t, n, m in recent if m == mid]
            tok = sum(n for _, n in mine)
            if len(mine) >= ml["rpm"] or (mine and tok + estimate > ml["tpm"]):
                waits.append(60 - (now - min(t for t, _ in mine)))
                continue
            rows.append((now, estimate, mid))
            _write(f, rows)
            return mid, 0
        _write(f, rows)
        return None, max(1.0, min(waits or [10.0]))


def call(key, model, messages, tools):
    body = {"model": model, "messages": messages, "tools": tools}
    estimate = len(json.dumps(body)) // 3 + 1500	# prompt + room for the answer
    errors = 0
    while errors < 12:
        lim = limits()
        if model == "auto":
            ready = ready_models(key)
            cands = [m for m in lim["prefer"] if m in ready] + ["auto"]
        else:
            cands = [model]
        mid, wait = _reserve(estimate, cands, lim)
        if not mid:
            time.sleep(min(wait, 60))
            continue
        body["model"] = mid
        r = None
        try:
            r = requests.post(API, headers={"Authorization": f"Bearer {key}"},
                              json=body, timeout=300)
            if r.status_code == 200:
                out = r.json()
                used = int((out.get("usage") or {}).get("total_tokens") or estimate)
                if used > estimate:	# booked too little: add the rest
                    _ledger_add(used - estimate, mid)
                out["_picked"] = mid
                return out
            err, code = f"HTTP {r.status_code}: {r.text[:300]}", r.status_code
        except requests.RequestException as e:
            err, code = str(e), 0
        errors += 1
        print(f"api error on {mid} ({err})", file=sys.stderr, flush=True)
        if mid != "auto" and code in (400, 404, 413, 422, 429):
            # this model, not the gateway: rest it and try the next one now.
            # A 429 also teaches its limit: what we sent it in the last
            # minute was too much.
            now = time.time()
            rest = 90 if code == 429 else 900
            ra = r.headers.get("retry-after", "")
            if ra.isdigit():
                rest = max(rest, int(ra))
            # the gateway (FreeLLMAPI-style) says when the model is free again ("retryAtMs")
            m = re.search(r'"retryAtMs"\s*:\s*(\d+)', r.text)
            if m:
                rest = max(30, int(m.group(1)) / 1000 - now)
            v = {"until": now + rest}
            # a short wait means too many tokens in the minute: learn the
            # limit. A long one is a used-up quota, not a per-minute limit.
            if code == 429 and rest <= 120:
                with _locked(TPM_LEDGER) as f:
                    rows = _rows(f, now)
                sent = sum(n for t, n, m in rows if m == mid and now - t < 60)
                if sent and sent <= model_limit(lim, mid)["tpm"]:
                    v["tpm"] = max(4000, int(sent * 0.8))
            learn(mid, **v)
            continue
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


def pick_reviewer(worker, key):
    """A model ranked above the worker in the prefer list, ready now, best
    first; None = nobody above it (the worker was the best): Claude."""
    lim = limits()
    prefer = lim["prefer"]
    top = prefer.index(worker) if worker in prefer else len(prefer)
    ready = ready_models(key)
    now = time.time()
    for m in prefer[:top]:
        if m in ready and model_limit(lim, m).get("until", 0) <= now:
            return m
    return None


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
    reviewer = pick_reviewer(worker, key)
    if not reviewer:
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
            d = call(key, reviewer, messages, TOOLS)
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
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from keyring import keyring as kr	# the bundled keyring/ package
        k = kr.get_key("llm")
        if k:
            return k.strip()
    except Exception:
        pass
    p = os.path.expanduser("~/.config/agent-keys/llm.key")
    if os.path.exists(p):
        return open(p).read().strip()
    raise SystemExit("no API key: set AGENT_API_KEY, keyring 'llm' or ~/.config/agent-keys/llm.key")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("task")
    ap.add_argument("--model", default="auto")
    ap.add_argument("--max-steps", type=int, default=25)
    ap.add_argument("--no-review", action="store_true",
                    help="skip the second pass by a better-ranked model")
    a = ap.parse_args()

    key = api_key()
    task_path = expand(a.task)
    name = os.path.splitext(os.path.basename(task_path))[0]
    m = re.match(r"(\d+)", name)
    num = m.group(1) if m else name
    os.makedirs(os.path.join(GEMINI, "logs"), exist_ok=True)
    log = open(os.path.join(GEMINI, "logs", name + ".jsonl"), "a")

    text = open(task_path).read()
    tools, impl, system = TOOLS, dict(IMPL), SYSTEM
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": text}]
    # reports the task asks for: backquoted paths inside the data folder
    wanted = [expand(p) for p in re.findall(r"`([^`\s]+)`", text)
              if not p.endswith("/") and (expand(p) + "/").startswith(GEMINI + "/")]
    t0 = time.time()
    steps_by = {}
    nudges = 0
    for step in range(a.max_steps):
        compact(messages)
        if step == a.max_steps - 5 and any(not os.path.exists(w) for w in wanted):
            # owner's rule: never end a task empty-handed
            messages.append({"role": "user", "content":
                "Restano 5 passi. Scrivi ADESSO il report con write_file usando solo "
                "quello che hai già trovato; quello che manca scrivilo come "
                "\"da verificare\". Non fare altre ricerche."})
        d = call(key, a.model, messages, tools)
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
            fake = re.search(r"<invoke|function_call|<tool_call|\"name\"\s*:\s*\"(grep|read_file|run|write_file)", content)
            if fake or missing:
                nudges += 1
                why = ("Hai scritto una chiamata a strumento come testo: usa il tool calling vero."
                       if fake else
                       "Il compito non è finito: manca " + ", ".join(missing) + ". Scrivilo con write_file.")
                messages.append({"role": "user", "content": why + " Poi continua il compito."})
                log.write(json.dumps({"step": step, "t": round(time.time(), 1), "nudge": why}) + "\n")
                continue
        if not calls:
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
            print(f"[{name}] fine dopo {step + 1} passi ({d.get('model')}):\n{msg.get('content')}")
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
    print(f"[{name}] interrotto: {a.max_steps} passi senza fine", file=sys.stderr)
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
