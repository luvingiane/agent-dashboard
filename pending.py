#!/usr/bin/env python3
"""Print the tasks still to run, one path per line, in queue order.

Called by queue.sh every time a slot frees up, so new tasks, priority
changes and the owner's corrections are seen at once.
  pending.py DATA_DIR      (DATA_DIR = gemini/: tasks/, review/, STATO.md)

Order: priority (DATA_DIR/priority.json: 2 high, 1 normal, 0 low), then
task number. A task is to run while STATO.md has no "FATTO <n>" line
and no agent.py / cli-run.sh is running it.

Rework: a finished task whose review (review/<task>.md) starts with
"VERDETTO: SCARTATO" is queued again EVERY time it is discarded. Its old
report(s) and review are moved to rework/<task>/ (a file already there is
kept as <name>.1, <name>.2, ... so no report is lost), the review is
appended to the task file, the FATTO line is removed and rework.json only
records when it happened. Tasks still running are left alone (agent.py
writes FATTO before its own review pass).
"""
import glob
import json
import os
import re
import shutil
import sys
import time

G = os.path.abspath(sys.argv[1])
TASKS = os.path.join(G, "tasks")
REVIEW = os.path.join(G, "review")
STATO = os.path.join(G, "STATO.md")
REWORK = os.path.join(G, "rework.json")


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


def running_tasks():
    names = set()
    for c in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(c, "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if any(a.endswith(b"agent.py") or a.endswith(b"cli-run.sh") for a in args):
            for a in args:
                if a.endswith(b".md") and b"/tasks/" in a:
                    names.add(os.path.basename(a.decode(errors="replace"))[:-3])
    return names


def tasks():
    out = []
    for p in glob.glob(os.path.join(TASKS, "*.md")):
        name = os.path.basename(p)[:-3]
        m = re.match(r"(\d+)", name)
        if m:
            out.append((int(m.group(1)), name, p))
    return out


def done_set():
    return {int(m) for m in re.findall(r"^\s*FATTO\s+(\d+)\s*$", read(STATO), re.M)}


def reports_of(text):
    """Report files named in the task (`path` under gemini/), as the dashboard finds them."""
    out = []
    for p in re.findall(r"`([^`\s]+)`", text):
        full = os.path.abspath(os.path.expanduser(p))
        if not p.endswith("/") and full.startswith(G + "/") and full not in out:
            out.append(full)
    return out


def move_versioned(src, dst):
    """Move src to dst; a file already at dst is kept as <name>.1, <name>.2, ..."""
    if os.path.exists(dst):
        base, ext = os.path.splitext(dst)
        n = 1
        while os.path.exists("%s.%d%s" % (base, n, ext)):
            n += 1
        os.rename(dst, "%s.%d%s" % (base, n, ext))
    shutil.move(src, dst)


def rework(num, name, path, review_text):
    dest = os.path.join(G, "rework", name)
    os.makedirs(dest, exist_ok=True)
    for rep in reports_of(read(path)):
        if os.path.isfile(rep):
            move_versioned(rep, os.path.join(dest, os.path.basename(rep)))
    for suffix in (".md", ".claude.md"):
        r = os.path.join(REVIEW, name + suffix)
        if os.path.exists(r):
            move_versioned(r, os.path.join(dest, "review" + suffix))
    with open(path, "a") as f:
        f.write("\n\n## Revisione precedente: SCARTATO (%s)\n"
                "Il report precedente è stato scartato. Errori trovati dal revisore:\n\n"
                "%s\n\n"
                "Rifai il compito da capo. Non fidarti del report vecchio: controlla ogni riga e "
                "ogni valore con read_file o grep prima di scriverlo; se non trovi una cosa scrivi "
                "\"non trovato\".\n" % (time.strftime("%Y-%m-%d %H:%M"), review_text.strip()))
    keep = [l for l in read(STATO).splitlines()
            if not re.match(r"^\s*FATTO\s+%d\s*$" % num, l)]
    with open(STATO, "w") as f:
        f.write("\n".join(keep) + "\n")
    print("%s rework %s (scartato, rimesso in coda)"
          % (time.strftime("%T"), name), file=sys.stderr, flush=True)


def main():
    ts = tasks()
    rw = load(REWORK, None)
    first = rw is None
    rw = rw or {}
    done = done_set()
    busy = running_tasks()
    for num, name, path in ts:
        r = read(os.path.join(REVIEW, name + ".md"))
        if not r.split("\n", 1)[0].upper().startswith("VERDETTO: SCARTATO"):
            continue
        if num not in done or name in busy:
            continue
        if str(num) in rw:
            continue	# rework automatico UNA sola volta: basta loop infiniti
        if first:
            # first run: the old discarded tasks are history, not to redo
            rw[str(num)] = "prima del rework automatico"
            continue
        rework(num, name, path, r)
        rw[str(num)] = time.strftime("%Y-%m-%d %H:%M")
        done.discard(num)
    if first or rw != load(REWORK, {}):
        save(REWORK, rw)

    prio = load(os.path.join(G, "priority.json"), {})
    # running tasks are left out (matched on agent.py's real arguments, not
    # pgrep -f, which also matches any command line that quotes the names)
    todo = sorted((-int(prio.get(str(num), 1)), num, path)
                  for num, name, path in ts if num not in done and name not in busy)
    print("\n".join(p for _, _, p in todo))


if __name__ == "__main__":
    main()
