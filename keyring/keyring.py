#!/usr/bin/env python3
"""Simple keyring - store secrets in ~/.config/agent-keys/keys.json with 0o600 perms."""

import json
import os
import stat

_DIR = os.path.expanduser("~/.config/agent-keys")
_FILE = os.path.join(_DIR, "keys.json")


def _ensure():
    os.makedirs(_DIR, mode=0o700, exist_ok=True)
    if not os.path.exists(_FILE):
        with open(_FILE, "w") as f:
            json.dump({}, f)
    os.chmod(_FILE, 0o600)


def get_key(name: str) -> str | None:
    _ensure()
    try:
        with open(_FILE, "r") as f:
            data = json.load(f)
        return data.get(name)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def set_key(name: str, value: str) -> None:
    _ensure()
    with open(_FILE, "r") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            data = {}
    data[name] = value
    with open(_FILE, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(_FILE, 0o600)
