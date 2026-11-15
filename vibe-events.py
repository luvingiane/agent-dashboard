#!/usr/bin/env python3
"""Filter on the ssh pipe of a remote CLI task (cli-run.sh, vibe@host).

  ... | ssh host remote-worker.py | vibe-events.py <result-file> <task> <task.jsonl>

remote-worker.py streams {"progress": text} lines while the CLI works and, as
the last line, the result {"exit":..., "text":..., "files":..., "usage":...}.
Here the progress lines become the same chat events agent.py writes in
logs/<task>.jsonl (so the dashboard shows who works, bubbles, steps, start/end
times and tokens like for any other executor), the result goes to <result-file>
for cli-run.sh, and only heartbeats / unknown lines are printed (task log).
"""
import json
import re
import sys
import time

out, name, jsonl = sys.argv[1:4]
MODEL = "cli:vibe"
last, step = "", 0
f = open(jsonl, "w")


def add(e):
    global step
    e["step"] = step
    e["t"] = round(time.time(), 1)
    step += 1
    f.write(json.dumps(e, ensure_ascii=False) + "\n")
    f.flush()


def tool(body, status):
    res = "fallito" if status == "failed" else ""
    m = re.match(r"^bash:\s*(.*)$", body, re.S)
    if m:
        return {"tool": "run", "args": json.dumps({"cmd": m.group(1)}, ensure_ascii=False), "result": res}
    m = re.match(r"^(?:Read|Reading)\s+(.*)$", body, re.S)
    if m:
        return {"tool": "read_file", "args": json.dumps({"path": m.group(1)}, ensure_ascii=False), "result": res}
    m = re.match(r"^(?:Writ\w*|Edit\w*|Creat\w*)\s+(.*)$", body, re.S)
    if m:
        return {"tool": "write_file", "args": json.dumps({"path": m.group(1)}, ensure_ascii=False), "result": res}
    m = re.match(r"^(?:Search\w*|grep|glob|find)\s*(.*)$", body, re.S | re.I)
    if m:
        return {"tool": "grep", "args": json.dumps({"pattern": m.group(1)}, ensure_ascii=False), "result": res}
    return {"tool": "tool", "args": json.dumps({"testo": body}, ensure_ascii=False), "result": res}


def final(d):
    u = d.get("usage") or {}
    n = int(u.get("total_tokens") or 0)
    model = u.get("model") or ""
    bits = ["Vibe ha finito (uscita %s)" % d.get("exit")]
    if n:
        bits.append("%d token (%d in, %d out, %d da cache)" % (n, u.get("input_tokens") or 0,
                                                              u.get("output_tokens") or 0, u.get("cached_input_tokens") or 0))
    if u.get("steps"):
        bits.append("%s passi" % u["steps"])
    if u.get("cost_usd"):
        bits.append("costo %.4f $" % u["cost_usd"])
    if model:
        bits.append("modello %s" % model)
    e = {"msg": {"content": ", ".join(bits) + "."}, "model": MODEL + (" · " + model if model else "")}
    if n:
        e["usage"] = {"total_tokens": n}
    add(e)


for line in sys.stdin:
    s = line.strip()
    if not s:
        continue
    try:
        d = json.loads(s)
    except ValueError:
        last = s
        continue
    if not (isinstance(d, dict) and list(d) == ["progress"]):
        last = s
        if isinstance(d, dict) and "exit" in d:
            final(d)
        continue
    txt = d["progress"]
    if txt == "callback" or txt.startswith("Reading API keys from the system keyring"):
        continue
    m = re.match(r"^pensa:\s*(.*)$", txt, re.S)
    if m:
        add({"msg": {"content": "*" + m.group(1).strip() + "*"}, "model": MODEL})
        continue
    m = re.match(r"^risposta:\s*(.*)$", txt, re.S)
    if m:
        add({"msg": {"content": m.group(1).strip()}, "model": MODEL})
        continue
    if txt.startswith("vivo da "):
        print("[%s] %s" % (name, txt), flush=True)
        continue
    m = re.match(r"^(.*?)\s*\[(completed|failed|running|cancelled|skipped|pending)\]\s*$", txt, re.S)
    if m:
        add(tool(m.group(1), m.group(2)))
        continue
    print("[%s] %s" % (name, txt), flush=True)
open(out, "w").write(last)
