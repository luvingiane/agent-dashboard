#!/usr/bin/env python3
"""Automatic review of finished remote-CLI tasks (Vibe reviews Vibe).

  make-review-task.py <data-dir> <task-name> [--finish]

Called by cli-run.sh when a remote task ends well:
  - a normal task N: creates the review task "<next>-revisione-N" (executor a
    Vibe slot, workdir of the repo) with N's task text and report pasted in;
  - with --finish on a review task: copies the reviewer's verdict
    (VERDETTO: OK|CORRETTO|SCARTATO) to review/<N's name>.md, where the
    dashboard reads it.
Review tasks are never reviewed again.
"""
import glob
import json
import os
import re
import sys

G = os.path.abspath(sys.argv[1])
name = sys.argv[2]
finish = "--finish" in sys.argv[3:]
# executor slot and repo folder of the review tasks (set them in the environment,
# e.g. AGENT_REVIEW_SLOT=cli:vibe@<host>)
REVIEW_SLOT = os.environ.get("AGENT_REVIEW_SLOT", "cli:vibe")
WORKDIR = os.environ.get("AGENT_REVIEW_WORKDIR") or os.environ.get("AGENT_WORKDIR", "")


def rj(fn):
    try:
        with open(os.path.join(G, fn)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def wj(fn, data):
    p = os.path.join(G, fn)
    with open(p + ".tmp", "w") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(p + ".tmp", p)


def read(p):
    try:
        with open(p, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


m = re.match(r"^(\d+)-revisione-(\d+)", name)
if finish:
    if not m:
        sys.exit(0)
    target = [os.path.basename(p)[:-3] for p in glob.glob(os.path.join(G, "tasks", m.group(2) + "-*.md"))
              if "-revisione-" not in os.path.basename(p)]
    rep = read(os.path.join(G, name + "-vibe.md"))
    v = re.search(r"VERDETTO:\s*(OK|CORRETTO|SCARTATO)", rep)
    if not target or not v:
        sys.exit(0)
    os.makedirs(os.path.join(G, "review"), exist_ok=True)
    with open(os.path.join(G, "review", target[0] + ".md"), "w") as f:
        f.write("VERDETTO: %s\nRevisione automatica fatta da Vibe (task %s).\n\n%s\n" % (v.group(1), name, rep))
    sys.exit(0)

if m:
    sys.exit(0)  # never review a review
num = int(re.match(r"^(\d+)", name).group(1))
if glob.glob(os.path.join(G, "tasks", "[0-9]*-revisione-%d.md" % num)):
    sys.exit(0)  # already has one
# the review starts from the handoff file cli-run.sh already writes for every task that
# passed the automatic checks (review/<task>.claude.md: task text, executor, report path)
task = read(os.path.join(G, "review", name + ".claude.md"))
report = read(os.path.join(G, name + "-vibe.md"))
if not task or not report:
    sys.exit(0)
nxt = max([int(re.match(r"^(\d+)", os.path.basename(p)).group(1)) for p in glob.glob(os.path.join(G, "tasks", "[0-9]*.md"))] + [0]) + 1
new = "%d-revisione-%d" % (nxt, num)
body = """# Compito %d — Revisione del compito %d (%s)
Sei il revisore: verifica il report del compito %d contro i SORGENTI, non fidarti di niente (i modelli inventano righe, valori e nomi).
Scrivi il report con le sei sezioni obbligatorie; nella sezione "## Fatto" la PRIMA riga deve essere esattamente una di:
`VERDETTO: OK` (tutto verificato), `VERDETTO: CORRETTO` (errori piccoli, li correggi tu nel report) oppure `VERDETTO: SCARTATO` (da rifare), poi l'elenco dei controlli.

## Come
1. Per ogni citazione `file:riga`, valore, registro, nome di funzione o comando del report: aprila nel repo (sola lettura, la cartella di lavoro del compito) e scrivi se combacia (anche il lato positivo: se dice "non esiste", cerca davvero).
2. I file prodotti dal compito (patch, sorgenti, dtsi) possono stare in `~/.cache/agent-dashboard/runs/%s/`: se ci sono, controlla che compilino/applichino (`patch --dry-run`, `dtc`, `make` solo sul tuo albero di lavoro) e che facciano quel che il report dice.
3. Cerca i rischi: valori che potrebbero bloccare il dispositivo, scritture a registri senza guardia, promesse non verificate ("fatto" senza comando e esito).
4. Se il compito indica un dispositivo o un servizio in sola lettura, usalo solo per confrontare con lo stato reale.

## Consegna esistente (review/%s.claude.md: compito, esecutore, percorso del report)
%s

## Report da verificare
%s
""" % (nxt, num, name, num, name, name, task.strip()[:8000], report.strip()[:30000])
with open(os.path.join(G, "tasks", new + ".md"), "w") as f:
    f.write(body)
models = rj("task-models.json")
models[str(nxt)] = REVIEW_SLOT
wj("task-models.json", models)
wd = rj("task-workdirs.json")
wd[str(nxt)] = WORKDIR
wj("task-workdirs.json", wd)
print("creata la revisione", new)
