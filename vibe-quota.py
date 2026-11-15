#!/usr/bin/env python3
"""Quota di Mistral Vibe per la dashboard (codexbar non supporta Mistral su Linux).

Stampa su stdout una LISTA JSON con lo STESSO schema di `codexbar usage --json`
(il consumatore è _read_plan_quota() di dashboard.py:
json.loads(out)[0]["usage"]["primary"]["usedPercent"], "resetsAt", "pace"["secondary"]["summary"]).

Fonti provate in ordine:
  1. file puntato da AGENT_VIBE_QUOTA_JSON (default ~/.config/vibe/quota.json) con
     {"pct": 0-100, "resets": "ISO o testo", "plan": "...", "pace": "..."} (anche {"usage": {...}}
     gia' in schema codexbar viene accettato e passato tale quale);
  2. `vibe quota --json` / `vibe usage --json` (output atteso: {"pct": ..., "resets": ...}).
Nessuna fonte disponibile: lista vuota (la voce "vibe" resta assente da cli-quota.json, nessun errore).
Mai stampare chiavi o dati sensibili; la CLI non viene installata da questo script.
"""
import json
import os
import subprocess
import sys

WINDOW_MIN = 300  # la finestra del piano Mistral (5 h); la label la fa il consumatore


def codexbar_shape(pct, resets, plan, pace):
    return [{"usage": {"primary": {"usedPercent": float(pct),
                                   "windowMinutes": WINDOW_MIN,
                                   "resetsAt": resets or ""}},
             "pace": {"secondary": {"summary": pace or ""}},
             "loginMethod": plan or ""}]


def main():
    src = os.environ.get("AGENT_VIBE_QUOTA_JSON") or os.path.expanduser("~/.config/vibe/quota.json")
    data = None
    try:
        with open(src) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        for args in (["vibe", "quota", "--json"], ["vibe", "usage", "--json"]):
            try:
                r = subprocess.run(args, capture_output=True, text=True, timeout=30)
                if r.returncode == 0 and r.stdout.strip():
                    data = json.loads(r.stdout)
                    if isinstance(data, dict):
                        break
                data = None
            except (OSError, ValueError, subprocess.TimeoutExpired):
                data = None
    if not isinstance(data, dict):
        print("[]")
        return
    if isinstance(data.get("usage"), dict):  # gia' in schema codexbar
        print(json.dumps([data]))
        return
    try:
        pct = float(data.get("pct"))
    except (TypeError, ValueError):
        print("[]")
        return
    print(json.dumps(codexbar_shape(pct, data.get("resets"), data.get("plan"), data.get("pace"))))


if __name__ == "__main__":
    main()
