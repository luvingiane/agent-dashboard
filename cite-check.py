#!/usr/bin/env python3
"""Controlla le citazioni file:riga di un report del supplente.

Uso: cite-check.py <radice-repo> <report.md> [sottocartella-sorgenti ...]

Stampa una riga per ogni citazione sbagliata e esce 0. Esce 2 solo se il controllo stesso fallisce.
Un percorso con cartelle viene cercato nella radice e nelle sottocartelle indicate; un nome senza
cartelle viene cercato per nome in tutta la radice. Basta che una copia del file esista con abbastanza righe: così non scarta lavoro
giusto solo perché il nome è in un albero diverso.
"""
import os
import re
import sys

CITE = re.compile(r"((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:c|h|dts|dtsi|py|sh|md|yaml|patch|json)):(\d+)")


def index_basenames(repo):
    found = {}
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            found.setdefault(name, []).append(os.path.join(dirpath, name))
    return found


def line_count(path):
    with open(path, errors="replace") as f:
        return sum(1 for _ in f)


def main():
    repo, report = sys.argv[1], sys.argv[2]
    roots = [""] + sys.argv[3:]
    text = open(report, errors="replace").read()
    names = index_basenames(repo)
    seen = set()
    for m in CITE.finditer(text):
        cited, line = m.group(1), int(m.group(2))
        if (cited, line) in seen:
            continue
        seen.add((cited, line))
        if "/" in cited:
            candidates = [os.path.join(repo, r, cited) for r in roots]
            candidates = [c for c in candidates if os.path.isfile(c)]
        else:
            candidates = names.get(cited, [])
        if not candidates:
            print("citazione a file inesistente: %s:%d" % (cited, line))
            continue
        if max(line_count(c) for c in candidates) < line:
            print("citazione oltre la fine del file: %s:%d" % (cited, line))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # il controllo non deve mai passare in silenzio se si rompe
        print("errore del controllo citazioni: %s" % e, file=sys.stderr)
        sys.exit(2)
