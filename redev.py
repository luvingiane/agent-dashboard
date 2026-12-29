#!/usr/bin/env python3
"""redev: the only process that touches the devices on the USB bench. Read-only.

It runs outside the agents' container, as its own user, and answers one JSON
request per connection on a unix socket:
  {"op":"list"}                       devices seen now or before
  {"op":"device","id":I}              one device: card, history, past readings
  {"op":"recon","id":I}               start a reading (fixed list of commands)
  {"op":"file","id":I,"run":R,"name":N}   text of one reading
  {"op":"name","id":I,"name":T}       the owner's name for it
There is no free command and no write to a device. Everything that leaves the
socket has serials, IMEI and MAC addresses masked: agents may read it and the
models are external. Raw files stay in DATA/devices (mode 700).

A device belongs to the bench when this user can write its USB node: udev on
the host decides that by port, so no list of vendors is needed.
Environment: REDEV_DATA (/srv/redev), REDEV_SOCK (DATA/run/sock), REDEV_GID
(group allowed on the socket), REDEV_SYS, REDEV_DEV (tests).
"""
import glob
import hashlib
import json
import os
import re
import socketserver
import subprocess
import threading
import time

SYS = os.environ.get("REDEV_SYS", "/sys/bus/usb/devices")
DEV = os.environ.get("REDEV_DEV", "/dev/bus/usb")
DATA = os.environ.get("REDEV_DATA", "/srv/redev")
SOCK = os.environ.get("REDEV_SOCK", os.path.join(DATA, "run", "sock"))
CARDS = os.path.join(DATA, "devices")
# serials shared by many devices: they do not identify one
GENERIC = {"", "op2boot", "0123456789abcdef", "unknown", "(null)"}
SAME_PORT_S = 180	# a device without a serial is the one that left this port within this time

STATES = {	# state -> (label, what it means, can it be read)
    "fastboot": ("Fastboot", "Bootloader in ascolto", True),
    "adb": ("Android (adb)", "Sistema avviato, adb autorizzato", True),
    "recovery": ("Recovery", "Recovery con adb", True),
    "non-autorizzato": ("adb non autorizzato", "Accetta la richiesta sullo schermo del telefono", False),
    "adb-offline": ("adb in attesa", "Il telefono non risponde ancora ad adb", False),
    "gadget": ("Linux (rete e seriale)", "Sistema avviato, collegato come rete USB", True),
    "crash": ("Crash Qualcomm", "Memoria in attesa di essere scaricata", True),
    "edl": ("EDL", "Modalità di emergenza Qualcomm 9008", True),
    "download": ("Download (Samsung)", "Modalità Odin: aspetta un firmware dal computer", True),
    "bootrom": ("Avvio di basso livello", "Il processore aspetta un programma via USB, prima del bootloader", True),
    "senza-adb": ("Android senza adb", "Collegato solo per i file: attiva il debug USB nelle opzioni sviluppatore", True),
    "altro": ("Collegato", "Stato non riconosciuto", True),
    "assente": ("Scollegato", "", False),
}

lock = threading.RLock()
bench = {}	# id -> card
ports = {}	# port -> (id, last time seen there)


def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def save(card):
    d = os.path.join(CARDS, card["id"])
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, "card.json.tmp")
    with open(tmp, "w") as f:
        json.dump({k: v for k, v in card.items() if k != "busy"}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(d, "card.json"))


def history(card, state, port):
    with open(os.path.join(CARDS, card["id"], "history.jsonl"), "a") as f:
        f.write(json.dumps({"t": round(time.time()), "state": state, "port": port}) + "\n")


# modes that only the USB id tells apart (vendor:product, or a whole vendor prefix)
BY_ID = {"05c6:9008": "edl", "05c6:900e": "crash",
         "04e8:685d": "download", "04e8:6601": "download", "04e8:68c3": "download",	# Samsung Odin/Loke
         "04e8:1234": "bootrom",	# Exynos
         "0e8d:0003": "bootrom", "0e8d:2000": "bootrom", "0e8d:2001": "bootrom",	# MediaTek BROM and preloader
         "1782:4d00": "bootrom", "1f3a:efe8": "bootrom",	# Unisoc, Allwinner FEL
         "05ac:1227": "bootrom", "05ac:1281": "bootrom",	# Apple DFU and recovery
         "0955:7": "bootrom", "2207:": "bootrom", "12d1:3609": "bootrom"}	# NVIDIA APX, Rockchip, HiSilicon


def usb_state(vidpid, ifaces):
    known = next((s for k, s in BY_ID.items() if vidpid.startswith(k)), "")
    if known and "ff/42/01" not in ifaces and "ff/42/03" not in ifaces:
        return known
    if "ff/42/03" in ifaces:
        return "fastboot"
    if "ff/42/01" in ifaces:
        return "adb"
    if any(i.startswith(("02/0d", "02/06", "02/02", "e0/01/03")) for i in ifaces):
        return "gadget"
    if any(i.startswith(("06/01", "08/06")) for i in ifaces):	# MTP/PTP, mass storage
        return "senza-adb"
    return "altro"


def adb_states():
    """USB port -> adb's own word for the device state."""
    out = run(["adb", "devices", "-l"], 8)[1]
    return {m.group(2): m.group(1) for m in re.finditer(r"(?m)^\S+\s+(.+?)\s+usb:(\S+)", out)}


def scan():
    found = []
    for d in sorted(glob.glob(os.path.join(SYS, "*"))):
        port = os.path.basename(d)
        if ":" in port or not re.match(r"\d+-", port) or read(d + "/bDeviceClass") == "09":
            continue
        try:
            node = os.path.join(DEV, "%03d" % int(read(d + "/busnum")), "%03d" % int(read(d + "/devnum")))
        except ValueError:
            continue
        if not os.access(node, os.W_OK):
            continue
        ifaces = ["/".join(read(os.path.join(i, "bInterface" + k)) for k in ("Class", "SubClass", "Protocol"))
                  for i in glob.glob(d + "/*:*")]
        vidpid = read(d + "/idVendor") + ":" + read(d + "/idProduct")
        found.append({
            "port": port, "usb": vidpid, "serial": read(d + "/serial"), "state": usb_state(vidpid, ifaces),
            "maker": read(d + "/manufacturer")[:60], "product": read(d + "/product")[:60],
            "speed": read(d + "/speed"),
            "tty": sorted(os.path.basename(t) for t in glob.glob(d + "/*:*/tty/*")),
            "net": sorted(os.path.basename(n) for n in glob.glob(d + "/*:*/net/*"))})
    if any(u["state"] == "adb" for u in found):
        adb = adb_states()
        for u in found:
            if u["state"] == "adb":
                w = adb.get(u["port"], "offline")
                u["state"] = "adb" if w == "device" else "recovery" if w in ("recovery", "sideload", "rescue") \
                    else "non-autorizzato" if w.startswith(("unauthorized", "no permissions")) else "adb-offline"
    return found


def identify(u, now):
    """(id, inferred). Crash, EDL and the like carry no trustworthy serial: there the
    device is the one that was on the same port a moment ago."""
    s = u["serial"]
    if s.lower() not in GENERIC and u["state"] not in ("crash", "edl", "download", "bootrom"):
        return "d" + hashlib.sha256(s.encode()).hexdigest()[:10], False
    last = ports.get(u["port"])
    if last and now - last[1] <= SAME_PORT_S:
        return last[0], True
    return "porta-" + re.sub(r"\W", "_", u["port"]), True


def tick(now=None):
    now = now or time.time()
    found = scan()
    with lock:
        here = set()
        for u in found:
            i, inferred = identify(u, now)
            if i in here:
                continue
            here.add(i)
            ports[u["port"]] = (i, now)
            c = bench.get(i)
            new = c is None
            if new:
                c = bench[i] = {"id": i, "name": "", "serial": "", "facts": {}, "state": "assente", "first": round(now)}
                os.makedirs(os.path.join(CARDS, i), exist_ok=True)
            changed = new or c["state"] != u["state"] or c.get("port") != u["port"]
            if not inferred:
                c["serial"] = u["serial"]
            c.update({k: u[k] for k in ("port", "usb", "state", "maker", "product", "speed", "tty", "net")},
                     inferred=inferred, seen=round(now))
            if changed:
                c["since"] = round(now)
                history(c, u["state"], u["port"])
                save(c)
        for i, c in bench.items():
            if i not in here and c["state"] != "assente":
                c.update(state="assente", since=round(now), tty=[], net=[])
                history(c, "assente", c.get("port", ""))
                save(c)


def load():
    for p in glob.glob(os.path.join(CARDS, "*", "card.json")):
        try:
            c = json.loads(read(p))
            bench[c["id"]] = dict(c, state="assente", tty=[], net=[])
        except (ValueError, KeyError):
            continue


def run(argv, timeout):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        return 124, "tempo scaduto (%d s)\n" % timeout
    except OSError as e:
        return 127, str(e) + "\n"


BYNAME = "ls -l /dev/block/bootdevice/by-name/ 2>/dev/null || ls -l /dev/block/platform/*/by-name/"
ADB = [	# from the owner's recon.sh: reads only
    ("proprieta", "Proprietà di sistema", "getprop"),
    ("kernel", "Kernel", "uname -a; cat /proc/cmdline 2>/dev/null"),
    ("utente", "Utente e root", "id; su -c id 2>&1"),
    ("cpu", "Processore", "cat /proc/cpuinfo"),
    ("memoria", "Memoria", "cat /proc/meminfo"),
    ("partizioni", "Partizioni", "cat /proc/partitions; " + BYNAME),
    ("montaggi", "File system montati", "cat /proc/mounts; df"),
    ("dmesg", "Messaggi del kernel", "dmesg 2>/dev/null || su -c dmesg"),
    ("pstore", "Ultimo crash (pstore)", "cat /sys/fs/pstore/* 2>/dev/null || su -c 'cat /sys/fs/pstore/*'"),
    ("dispositivi", "Bus e ingressi", "for d in /sys/bus/i2c/devices/*; do echo \"$d $(cat $d/name 2>/dev/null)\"; done; "
     "cat /proc/bus/input/devices"),
    ("batteria", "Batteria", "dumpsys battery 2>/dev/null; cat /sys/class/power_supply/*/uevent 2>/dev/null"),
]


def steps(c):
    """(file name, label, command, timeout) for the state the device is in."""
    at = "usb:" + c["port"]
    bus = [("usb", "Descrittori USB", ["lsusb", "-v", "-d", c["usb"]], 15)]
    if c["state"] == "fastboot":
        return [("variabili", "Variabili di fastboot", ["fastboot", "-s", at, "getvar", "all"], 20),
                ("bootloader", "Stato del bootloader", ["fastboot", "-s", at, "oem", "device-info"], 15)] + bus
    if c["state"] in ("adb", "recovery"):
        return [(n, l, ["adb", "-s", at, "shell", cmd], 60) for n, l, cmd in ADB] + bus
    if c["state"] == "gadget":
        return bus + [("rete", "Rete USB", ["ip", "-s", "addr", "show", "dev", n], 5) for n in c["net"][:1]]
    return bus


def facts(name, text):
    """The few lines worth showing on the card."""
    out = {}

    def grab(label, pat):
        m = re.search(pat, text)
        if m and m.group(1).strip():
            out[label] = m.group(1).strip()[:80]
    if name == "variabili":
        grab("Piattaforma", r"(?m)product:\s*(\S+)")
        grab("Bootloader", r"version-bootloader:[ \t]*(\S+)")
        grab("Baseband", r"version-baseband:[ \t]*(\S+)")
        grab("Batteria", r"battery-voltage:[ \t]*(\S+)")
        if out.get("Batteria", "").isdigit():
            out["Batteria"] += " mV"
        m = re.search(r"partition-size:userdata:\s*(0x[0-9a-fA-F]+)", text)
        if m:
            out["Spazio dati"] = "%.1f GB" % (int(m.group(1), 16) / 1e9)
        out["Partizioni elencate"] = str(len(set(re.findall(r"partition-size:(\w+)", text))))
    if name == "bootloader":
        m = re.search(r"Device unlocked:\s*(\w+)", text)
        if m:
            out["Blocco"] = "sbloccato" if m.group(1) == "true" else "bloccato"
        m = re.search(r"Device tampered:\s*(\w+)", text)
        if m:
            out["Manomissione"] = "segnalata" if m.group(1) == "true" else "no"
    if name == "proprieta":
        for label, key in (("Marca", "ro.product.manufacturer"), ("Modello", "ro.product.model"),
                           ("Android", "ro.build.version.release"), ("Patch", "ro.build.version.security_patch"),
                           ("Piattaforma", "ro.board.platform"), ("Cifratura", "ro.crypto.state"),
                           ("Avvio verificato", "ro.boot.verifiedbootstate")):
            grab(label, r"\[%s\]: \[(.*?)\]" % re.escape(key))
    if name == "kernel":
        grab("Kernel", r"Linux \S+ (\S+)")
    return out


def recon(c):
    d = os.path.join(CARDS, c["id"], "recon", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(d, exist_ok=True)
    todo, index, got = steps(c), [], {}
    start = c["state"]
    try:
        for n, (name, label, argv, timeout) in enumerate(todo):
            with lock:
                c["busy"] = {"label": label, "n": n + 1, "of": len(todo)}
                if c["state"] != start:	# unplugged or rebooted meanwhile
                    break
            code, text = run(argv, timeout)
            raw = text.encode()
            with open(os.path.join(d, name + ".txt"), "wb") as f:
                f.write(raw)
            index.append({"name": name, "label": label, "ok": code == 0 and bool(text.strip()), "code": code,
                          "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
            got.update(facts(name, text))
    finally:
        with open(os.path.join(d, "index.json"), "w") as f:
            json.dump({"state": start, "t": round(time.time()), "complete": len(index) == len(todo), "files": index}, f)
        with lock:
            c.pop("busy", None)
            c["facts"].update(got)
            c["read"] = round(time.time())
            save(c)


def mask(text, card):
    s = card.get("serial", "")
    if len(s) >= 4:
        text = re.sub(re.escape(s), "<seriale>", text, flags=re.I)
    text = re.sub(r"(?im)^(.*\b(?:serial(?:no|number)?|imei|meid)\b\]?\s*:\s*).+$", r"\1<omesso>", text)
    text = re.sub(r"(?i)((?:serialno|imei)=)\S+", r"\1<omesso>", text)
    text = re.sub(r"(?<!\d)\d{15}(?!\d)", "<imei>", text)
    return re.sub(r"(?i)\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b", "<mac>", text)


def public(c):
    label, hint, readable = STATES[c["state"]]
    out = {k: c.get(k) for k in ("id", "name", "facts", "state", "port", "usb", "maker", "product", "speed", "tty",
                                 "net", "inferred", "since", "seen", "first", "read", "busy")}
    s = c.get("serial", "")
    out.update(label=label, hint=hint, readable=readable, present=c["state"] != "assente",
               serial="…" + s[-4:] if len(s) >= 8 else "")
    return json.loads(mask(json.dumps(out, ensure_ascii=False), c))


def answer(q):
    op = q.get("op")
    with lock:
        if op == "list":
            return {"devices": sorted((public(c) for c in bench.values()),
                                      key=lambda c: (not c["present"], -(c["seen"] or 0))), "at": time.time()}
        c = bench.get(str(q.get("id", "")))	# only known ids: never a path from outside
        if not c:
            return {"error": "dispositivo sconosciuto"}
        d = os.path.join(CARDS, c["id"])
        if op == "device":
            runs = []
            for p in sorted(glob.glob(os.path.join(d, "recon", "*", "index.json")), reverse=True)[:20]:
                try:
                    runs.append(dict(json.loads(read(p)), run=os.path.basename(os.path.dirname(p))))
                except ValueError:
                    continue
            hist = [json.loads(x) for x in read(os.path.join(d, "history.jsonl")).splitlines()[-60:]]
            return {"device": public(c), "runs": runs, "history": [
                dict(h, label=STATES.get(h["state"], (h["state"],))[0]) for h in reversed(hist)]}
        if op == "file":
            r, n = str(q.get("run", "")), str(q.get("name", ""))
            if not re.fullmatch(r"\d{8}-\d{6}", r) or not re.fullmatch(r"[a-z]{1,30}", n):
                return {"error": "lettura non valida"}
            p = os.path.join(d, "recon", r, n + ".txt")
            return {"text": mask(read(p), c)[:300000]} if os.path.exists(p) else {"error": "lettura non trovata"}
        if op == "name":
            c["name"] = re.sub(r"[\x00-\x1f<>]", "", str(q.get("name", ""))).strip()[:40]
            save(c)
            return {"device": public(c)}
        if op == "recon":
            if c.get("busy"):
                return {"error": "lettura già in corso"}
            if not STATES[c["state"]][2]:
                return {"error": "in questo stato il telefono non si può leggere"}
            c["busy"] = {"label": "Avvio", "n": 0, "of": 0}
            threading.Thread(target=recon, args=(c,), daemon=True).start()
            return {"device": public(c)}
    return {"error": "operazione sconosciuta"}


class Handler(socketserver.StreamRequestHandler):
    timeout = 10

    def handle(self):
        try:
            out = answer(json.loads(self.rfile.readline(10000)))
        except (ValueError, AttributeError):
            out = {"error": "richiesta non valida"}
        except Exception as e:	# one bad card must not take the service down
            out = {"error": "errore del servizio: %s" % type(e).__name__}
        self.wfile.write(json.dumps(out, ensure_ascii=False).encode())


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    os.umask(0o077)
    os.makedirs(CARDS, exist_ok=True)
    load()
    if os.path.exists(SOCK):
        os.remove(SOCK)
    srv = Server(SOCK, Handler)
    os.chmod(SOCK, 0o660)
    if os.environ.get("REDEV_GID"):
        os.chown(SOCK, -1, int(os.environ["REDEV_GID"]))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    while True:
        try:
            tick()
        except Exception as e:
            print("scansione: %s: %s" % (type(e).__name__, e), flush=True)
        time.sleep(2)


if __name__ == "__main__":
    main()
