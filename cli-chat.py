#!/usr/bin/env python3
"""Turn a CLI agent's text output (codex exec) into the dashboard's chat.

  cli-chat.py <task.out> <task.jsonl> [--follow PID] [--model NAME]

codex exec prints blocks that start with a line of their own: "codex" (what
it says to us), "thinking" (its reasoning, when summaries are on), "exec" (a
command and its output), "apply patch" (a file change), "tokens used". This
rewrites <task.jsonl> with the same events agent.py writes, so the dashboard
shows Codex's words as chat bubbles and its commands as steps:
  {"msg": {"content": ...}, "model": ...}    a bubble
  {"tool": ..., "args": "{...}", "result": ...}  a step you can open
With --follow it redoes this every 3 s while PID (cli-run.sh) is alive, then
once more at the end.
"""
import json
import os
import re
import sys
import time

HEADS = {"user", "codex", "thinking", "exec", "apply patch", "tokens used"}
ERR = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s+(ERROR|WARN)\s+(.*)")


TOOLS = {"Bash": ("run", "command", "cmd"), "Read": ("read_file", "file_path", "path"),
         "Edit": ("write_file", "file_path", "path"), "Write": ("write_file", "file_path", "path"),
         "MultiEdit": ("write_file", "file_path", "path"), "Grep": ("grep", "pattern", "pattern"),
         "Glob": ("list_dir", "pattern", "path")}


def parse_claude(lines):
    """claude -p --output-format stream-json: one JSON object per line."""
    ev, by_id, model = [], {}, "claude"
    for l in lines:
        if l.startswith("[") and re.match(r"^\[\d+-[^\]]+\] ", l):
            ev.append({"nudge": l.split("] ", 1)[1][:300]})
            continue
        try:
            d = json.loads(l)
        except ValueError:
            continue
        t = d.get("type")
        if t == "system" and d.get("model"):
            model = d["model"]
        m = d.get("message") or {}
        content = m.get("content") if isinstance(m, dict) else None
        if t == "assistant" and isinstance(content, list):
            for b in content:
                k = b.get("type")
                if k == "text" and b.get("text", "").strip():
                    ev.append({"msg": {"content": b["text"].strip()}, "model": "cli:claude · " + model})
                elif k == "thinking" and b.get("thinking", "").strip():
                    ev.append({"msg": {"content": "💭 *" + b["thinking"].strip().replace("\n", " ") + "*"},
                               "model": "cli:claude · " + model})
                elif k == "tool_use":
                    name, key, arg = TOOLS.get(b.get("name"), (b.get("name") or "tool", None, None))
                    inp = b.get("input") or {}
                    args = {arg: inp.get(key)} if key else inp
                    e = {"tool": name, "args": json.dumps(args, ensure_ascii=False)[:2000], "result": ""}
                    by_id[b.get("id")] = e
                    ev.append(e)
        elif t == "user" and isinstance(content, list):
            for b in content:
                if b.get("type") == "tool_result" and b.get("tool_use_id") in by_id:
                    r = b.get("content")
                    if isinstance(r, list):
                        r = "\n".join(x.get("text", "") for x in r if isinstance(x, dict))
                    by_id[b["tool_use_id"]]["result"] = str(r or "")[:2000]
        elif t == "result":
            u = d.get("usage") or {}
            n = sum(int(u.get(k) or 0) for k in ("input_tokens", "output_tokens",
                                                   "cache_creation_input_tokens", "cache_read_input_tokens"))
            for e in reversed(ev):
                if "msg" in e:
                    e["usage"] = {"total_tokens": n}
                    break
    return ev


def parse(text, model):
    lines = text.splitlines()
    if any(l.startswith('{"type"') for l in lines[:50]):
        return parse_claude(lines)
    # skip our own first line and Codex's header (between the "--------" lines)
    m = re.search(r"^model:\s*(\S+)", text, re.M)
    model = model or (m.group(1) if m else "codex")
    seps = [i for i, l in enumerate(lines[:40]) if l.strip() == "--------"]
    start = seps[1] + 1 if len(seps) >= 2 else 0
    blocks, cur = [], None
    for l in lines[start:]:
        if l.strip() in HEADS and l == l.strip():
            cur = [l.strip(), []]
            blocks.append(cur)
        elif ERR.match(l):
            blocks.append(["error", [ERR.match(l).group(2)]])
            cur = None
        elif l.startswith("[") and "] " in l and re.match(r"^\[\d+-[^\]]+\] ", l):
            blocks.append(["runner", [l.split("] ", 1)[1]]])	# cli-run.sh's own lines
            cur = None
        elif cur is not None:
            cur[1].append(l)
    ev = []
    for head, body in blocks:
        txt = "\n".join(body).strip()
        if head == "user":
            continue	# the task text: the dashboard already shows it
        if head == "codex" and txt:
            ev.append({"msg": {"content": txt}, "model": "cli:codex · " + model})
        elif head == "thinking" and txt:
            ev.append({"msg": {"content": "💭 *" + txt.replace("\n", " ") + "*"},
                       "model": "cli:codex · " + model})
        elif head == "exec":
            cmd = body[0] if body else ""
            cmd = re.sub(r"^/usr/bin/bash -lc ", "", cmd)
            cmd = re.sub(r" in /\S+$", "", cmd).strip("'\"")
            ev.append({"tool": "run", "args": json.dumps({"cmd": cmd}, ensure_ascii=False),
                       "result": "\n".join(body[1:]).strip()[:2000]})
        elif head == "apply patch":
            # changed files: "+++ b/<path>" lines of the diff
            files = re.findall(r"^\+\+\+ b/(\S+)", txt, re.M) or \
                [os.path.basename(l) for l in body if l.startswith("/")]
            ok = body[0].strip() if body else ""
            ev.append({"tool": "write_file",
                       "args": json.dumps({"path": ", ".join(dict.fromkeys(files)) or "file",
                                           "esito": ok}, ensure_ascii=False),
                       "result": txt[:2000]})
        elif head == "tokens used":
            # only the number on the first line ("64.228" / "64,228"); what
            # follows is Codex's final message, not part of the count
            n = int(re.sub(r"\D", "", body[0] if body else "") or 0)
            for e in reversed(ev):
                if "msg" in e:
                    e["usage"] = {"total_tokens": n}
                    break
        elif head == "error":
            ev.append({"nudge": "Codex segnala un errore: " + txt[:300]})
        elif head == "runner":
            ev.append({"nudge": txt[:300], "clock": txt[:8]})
    return ev


def write(out, dst, model):
    try:
        with open(out, errors="replace") as f:
            text = f.read()
    except OSError:
        return
    ev = parse(text, model)
    # times: cli-run.sh's own lines carry the clock (HH:MM:SS) of start and
    # end; the day is the output file's. Dashboard duration = first..last "t"
    mt = os.path.getmtime(out)
    day = time.strftime("%Y-%m-%d", time.localtime(mt))
    clocks = [time.mktime(time.strptime(day + " " + c, "%Y-%m-%d %H:%M:%S"))
              for c in re.findall(r"^\[\d+-[^\]]+\] (\d\d:\d\d:\d\d) ", text, re.M)]
    for i, e in enumerate(ev):
        e.pop("clock", None)
        e["step"] = i
    if ev:
        ev[0]["t"] = clocks[0] if clocks else round(mt, 1)
        ev[-1]["t"] = clocks[-1] if len(clocks) > 1 else round(mt, 1)
    tmp = dst + ".tmp"
    with open(tmp, "w") as f:
        for e in ev:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    os.replace(tmp, dst)


def main():
    a = sys.argv[1:]
    out, dst = a[0], a[1]
    pid = int(a[a.index("--follow") + 1]) if "--follow" in a else None
    model = a[a.index("--model") + 1] if "--model" in a else ""
    while pid:
        write(out, dst, model)
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(3)
    write(out, dst, model)


if __name__ == "__main__":
    main()
