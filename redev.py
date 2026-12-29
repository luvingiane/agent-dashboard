#!/usr/bin/env python3
"""redev: the only process that touches the devices on the USB bench. It reads by
itself; a command that can change a phone runs only after the owner's yes.

It runs outside the agents' container, as its own user, and answers one JSON
request per connection on a unix socket:
  {"op":"list"}                       devices seen now or before
  {"op":"device","id":I}              one device: card, history, past readings
  {"op":"recon","id":I}               start a reading (fixed list of commands)
  {"op":"file","id":I,"run":R,"name":N}   text of one reading
  {"op":"name","id":I,"name":T}       the owner's name for it
  {"op":"join","id":I,"into":J}       I is the same phone as J: one card
  {"op":"private","id":I}             serial, IMEI, MAC in clear: only for the owner's page
  {"op":"propose","id":I,"cmd":C,"why":W}   Claude asks to run a command on the phone
  {"op":"decide","id":I,"n":N,"ok":B}       the owner's answer, checked by the dashboard
The agents have no way here: no socket, no network, no tool.
A new device is read by itself once, in every state it shows up in.
Everything that leaves the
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

from readings import ANDROID, LINUX, ROOT, SECTIONS, drivers, facts, private

SYS = os.environ.get("REDEV_SYS", "/sys/bus/usb/devices")
DEV = os.environ.get("REDEV_DEV", "/dev/bus/usb")
DATA = os.environ.get("REDEV_DATA", "/srv/redev")
SOCK = os.environ.get("REDEV_SOCK", os.path.join(DATA, "run", "sock"))
CARDS = os.path.join(DATA, "devices")
KEY = os.path.join(DATA, "key", "id_ed25519")	# this service's own key: the owner puts the public half on a phone
HINTS = os.path.join(DATA, "hints.json")	# USB network MAC -> device, for phones whose Linux gives no serial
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
hints = {}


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
        json.dump({k: v for k, v in card.items() if k not in ("busy", "running")}, f, ensure_ascii=False, indent=1)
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
    return {m.group(2): m.group(1) for m in re.finditer(r"(?m)^\S+[ \t]+(.+?)[ \t]+usb:(\S+)", out)}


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
    known = next((hints[n] for n in u["net"] if hints.get(n) in bench), None)
    if known:
        return known, False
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
                c = bench[i] = {"id": i, "name": "", "serial": "", "facts": {}, "private": {}, "done": [], "state": "assente", "first": round(now)}
                os.makedirs(os.path.join(CARDS, i), exist_ok=True)
            changed = new or c["state"] != u["state"] or c.get("port") != u["port"]
            if not inferred and u["serial"].lower() not in GENERIC:
                c["serial"] = u["serial"]
            c.update({k: u[k] for k in ("port", "usb", "state", "maker", "product", "speed", "tty", "net")},
                     inferred=inferred, seen=round(now))
            if changed:
                c["since"] = round(now)
                history(c, u["state"], u["port"])
                save(c)
            # first time in this state: read it by itself, once it has been still for a while
            elif STATES[c["state"]][2] and c["state"] not in c.setdefault("done", []) and now - c["since"] > 12 and not c.get("busy"):
                c["done"].append(c["state"])
                start_recon(c)
        for i, c in bench.items():
            if i not in here and c["state"] != "assente":
                c.update(state="assente", since=round(now), tty=[], net=[])
                history(c, "assente", c.get("port", ""))
                save(c)


def load():
    for p in glob.glob(os.path.join(CARDS, "*", "card.json")):
        try:
            c = json.loads(read(p))
            if any(not isinstance(v, dict) for v in c["facts"].values()):
                c["facts"] = {}	# cards of the first version
            bench[c["id"]] = dict(c, state="assente", tty=[], net=[])
        except (ValueError, KeyError):
            continue
    try:
        hints.update(json.loads(read(HINTS) or "{}"))
    except ValueError:
        pass


def run(argv, timeout):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        return 124, "tempo scaduto (%d s)\n" % timeout
    except OSError as e:
        return 127, str(e) + "\n"


def gadget_host(c):
    """Address of a phone that shows up as a USB network: no address is fixed per
    phone. IPv6 link-local needs no set-up; else the .1 of the network it gave us."""
    for net in c["net"]:
        _, own = run(["ip", "-o", "addr", "show", "dev", net], 5)
        _, pong = run(["ping", "-6", "-c", "2", "-W", "1", "ff02::1%" + net], 6)
        for a in dict.fromkeys(re.findall(r"from (fe80::[0-9a-f:]+)", pong)):
            if a + "/" not in own:
                yield a + "%" + net
        m = re.search(r"inet (\d+\.\d+\.\d+)\.(\d+)/", own)
        if m and m.group(2) != "1":
            yield m.group(1) + ".1"


def ssh(host, cmd):
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", "-i", KEY, "root@" + host, cmd]


def steps(c):
    """(section, file name, label, command, timeout) for the state the device is in."""
    at = "usb:" + c["port"]
    bus = [("Identità", "usb", "Descrittori USB", ["lsusb", "-v", "-d", c["usb"]], 15)]
    if c["state"] == "fastboot":
        return [("Avvio", "variabili", "Variabili di fastboot", ["fastboot", "-s", at, "getvar", "all"], 20),
                ("Avvio", "bootloader", "Stato del bootloader", ["fastboot", "-s", at, "oem", "device-info"], 15)] + bus
    if c["state"] in ("adb", "recovery"):
        return [(sec, n, label, ["adb", "-s", at, "shell", ROOT + cmd + "\ntrue"], 45) for sec, n, label, cmd in ANDROID] + bus
    if c["state"] == "gadget":
        for host in gadget_host(c):
            if run(ssh(host, "true"), 8)[0] == 0:
                c["ssh"] = "ok"
                return [(sec, n, label, ssh(host, ROOT + cmd + "\ntrue"), 45) for sec, n, label, cmd in LINUX] + bus
        c["ssh"] = "chiave"
    return bus


# never, not even with a yes: what a phone does not come back from
FORBIDDEN = re.compile(r"(?i)(?:by-name/|by-partlabel/|\b(?:flash(?::raw)?|erase|format)\s+(?:--\S+\s+)*)(?:modem\w*|fsg|fsc|persist|aboot|abl|xbl\w*|sbl\w*|tz|rpm|hyp|pmic|efs|"
                       r"param|bootloader|devinfo|frp|sec|cdt|ddr|gpt)\b|/(?:persist|efs)(?:/|\b(?!\.))|\b(?:sgdisk|gdisk|parted|sfdisk|fdisk)\b"
                       r"|/dev/(?:block/)?mmcblk\d+(?:boot\d|rpmb)?(?![p\d])|/dev/(?:block/)?sd[a-z]\b|\b(?:oem|flashing)\s+(?:un)?lock|\bmkfs|\bwipefs|\bblkdiscard")
PROPOSAL_S = 900


def propose(c, cmd, why):
    if not cmd.strip() or len(cmd) > 4000:
        return {"error": "comando vuoto o troppo lungo"}
    if FORBIDDEN.search(cmd):
        return {"error": "vietato: tocca bootloader, partizioni critiche o la tabella delle partizioni"}
    if c["state"] not in ("adb", "recovery") and not (c["state"] == "gadget" and c.get("ssh") == "ok"):
        return {"error": "in questo stato non si possono eseguire comandi sul telefono"}
    if c.get("inferred"):
        return {"error": "identità del telefono non certa"}
    old = c.get("pending")
    if old and time.time() - old["t"] < PROPOSAL_S:
        return {"error": "c'è già un comando in attesa della conferma"}
    c["pending"] = {"n": int(time.time() * 1000), "cmd": cmd, "why": why[:600], "t": round(time.time()), "state": c["state"]}
    save(c)
    return {"n": c["pending"]["n"]}


def decide(c, n, ok):
    p = c.get("pending")
    if not p or p["n"] != n or time.time() - p["t"] > PROPOSAL_S:
        c.pop("pending", None)
        return {"error": "la richiesta è scaduta"}
    if ok and (c["state"] != p["state"] or c.get("inferred")):
        return {"error": "il telefono ha cambiato stato: richiesta annullata"}
    c.pop("pending")	# one yes, one run
    c["running"] = p
    threading.Thread(target=perform, args=(c, p, ok), daemon=True).start()
    return {"result": "eseguo" if ok else "rifiutato"}


def perform(c, p, ok):
    code, text = None, "rifiutato dal proprietario"
    try:
        if ok:
            host = next((h for h in gadget_host(c) if run(ssh(h, "true"), 8)[0] == 0), "") if c["state"] == "gadget" else ""
            argv = ["adb", "-s", "usb:" + c["port"], "shell", p["cmd"]] if c["state"] != "gadget" else ssh(host, p["cmd"])
            code, text = run(argv, 180)
    finally:
        with lock:
            c.pop("running", None)
            with open(os.path.join(CARDS, c["id"], "writes.jsonl"), "a") as f:
                f.write(json.dumps({**p, "ok": ok, "code": code, "out": text[-20000:], "end": round(time.time())}, ensure_ascii=False) + "\n")
            save(c)


def builds(c):
    """Boot images kept for this phone: DATA/builds/<id>/*.img, with a note in <name>.txt."""
    out = []
    for p in sorted(glob.glob(os.path.join(DATA, "builds", c["id"], "*.img")), key=os.path.getmtime, reverse=True)[:60]:
        with open(p, "rb") as f:
            head = f.read(2048)
        old = head[:8] == b"ANDROID!" and int.from_bytes(head[40:44], "little") < 3	# where the command line is
        out.append({"name": os.path.basename(p), "size": os.path.getsize(p), "t": round(os.path.getmtime(p)), "note": read(p[:-4] + ".txt")[:400],
                    "valid": head[:8] == b"ANDROID!", "cmdline": head[64:576].split(b"\0")[0].decode(errors="replace") if old else ""})
    return out


REBOOTS = {	# where it can go from each state: fixed commands, no AI needed
    "adb": {"sistema": "", "fastboot": "bootloader", "recovery": "recovery", "download": "download"},
    "fastboot": {"sistema": "continue", "fastboot": "reboot-bootloader"},
    "gadget": {"sistema": "reboot", "fastboot": "reboot bootloader"}}
REBOOTS["recovery"] = REBOOTS["adb"]


def targets(c):
    if c.get("inferred") or c["state"] == "gadget" and c.get("ssh") != "ok":
        return []
    samsung = "samsung" in (c.get("maker", "") + c["facts"].get("Identità", {}).get("Marca", "")).lower() or c.get("usb", "").startswith("04e8:")
    return [t for t in REBOOTS.get(c["state"], {}) if (t != "download" or samsung) and (t != "fastboot" or not samsung)]


def send_to(c, to):
    how, at = REBOOTS[c["state"]][to], "usb:" + c["port"]
    if c["state"] == "fastboot":
        return run(["fastboot", "-s", at, how], 20)
    if c["state"] == "gadget":
        host = next((h for h in gadget_host(c) if run(ssh(h, "true"), 8)[0] == 0), "")
        code, text = run(ssh(host, how), 15)
        return (0 if code in (0, 124, 255) and host else code or 1), text	# the connection drops while it goes down
    return run(["adb", "-s", at, "reboot", *([how] if how else [])], 20)


def go_to(c, to, build=""):
    """Restarts the phone somewhere; with a build, waits for fastboot and boots it from RAM. Nothing is written:
    a restart brings the installed system back."""
    b = next((b for b in builds(c) if b["name"] == build and b["valid"]), None) if build else None
    if build and not b:
        return {"error": "build non trovata o non valida"}
    if c.get("busy") or c.get("running"):
        return {"error": "il telefono è occupato"}
    if not (build and c["state"] == "fastboot" and not c.get("inferred")) and to not in targets(c):
        return {"error": "da questo stato non si può: usa i tasti del telefono"}
    what = "Avvio dalla RAM di " + build if build else "Riavvio: " + to
    c["running"] = p = {"n": int(time.time() * 1000), "cmd": what, "why": what, "t": round(time.time()), "state": c["state"]}

    def go():
        code, text = None, "errore"
        try:
            if not build or c["state"] != "fastboot":
                code, text = send_to(c, to)
            if build and not code:
                end = time.time() + 90
                while c["state"] != "fastboot" or c.get("inferred"):
                    if time.time() > end:
                        code, text = 1, "il telefono non è arrivato in fastboot entro 90 secondi"
                        break
                    time.sleep(1)
                else:
                    code, text = run(["fastboot", "-s", "usb:" + c["port"], "boot", os.path.join(DATA, "builds", c["id"], build)], 120)
        finally:
            with lock:
                c.pop("running", None)
                with open(os.path.join(CARDS, c["id"], "writes.jsonl"), "a") as f:
                    f.write(json.dumps({**p, "ok": True, "code": code, "out": text[-4000:], "end": round(time.time())}, ensure_ascii=False) + "\n")
    threading.Thread(target=go, daemon=True).start()
    return {"result": "in corso"}


def start_recon(c):
    c["busy"] = {"label": "Avvio", "n": 0, "of": 0}
    threading.Thread(target=recon, args=(c,), daemon=True).start()


def merge(into, new):
    for sec, v in new.items():
        into.setdefault(sec, {}).update(v)


def join(c, into):
    """Two cards, one phone: history and readings of c go into the other one."""
    src, dst = os.path.join(CARDS, c["id"]), os.path.join(CARDS, into["id"])
    lines = sorted((read(os.path.join(src, "history.jsonl")) + "\n" + read(os.path.join(dst, "history.jsonl"))).split("\n"),
                   key=lambda x: json.loads(x)["t"] if x else 0)
    with open(os.path.join(dst, "history.jsonl"), "w") as f:
        f.write("\n".join(x for x in lines if x) + "\n")
    os.makedirs(os.path.join(dst, "recon"), exist_ok=True)
    for p in glob.glob(os.path.join(src, "recon", "*")):
        to = os.path.join(dst, "recon", os.path.basename(p))
        if not os.path.exists(to):
            os.rename(p, to)
    old = {sec: dict(v) for sec, v in c["facts"].items()}
    merge(old, into["facts"])
    into.update(facts=old, private={**c.get("private", {}), **into.get("private", {})}, name=into["name"] or c["name"],
                first=min(into["first"], c["first"]), done=sorted(set(into.get("done", []) + c.get("done", []))))
    if c["state"] != "assente":	# the one plugged in now
        into.update({k: c[k] for k in ("port", "usb", "state", "maker", "product", "speed", "tty", "net", "since", "seen")}, inferred=False)
        ports[c["port"]] = (into["id"], time.time())
        for n in c["net"]:
            hints[n] = into["id"]
        with open(HINTS, "w") as f:
            json.dump(hints, f)
    os.rename(src, os.path.join(DATA, "joined-%s-%d" % (c["id"], time.time())))	# kept, out of the way
    del bench[c["id"]]
    save(into)


def recon(c):
    d = os.path.join(CARDS, c["id"], "recon", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(d, exist_ok=True)
    index, got, priv, todo, start, texts = [], {}, {}, [], c["state"], {}
    try:
        todo = steps(c)
        for n, (section, name, label, argv, timeout) in enumerate(todo):
            with lock:
                c["busy"] = {"label": label, "n": n + 1, "of": len(todo)}
                if c["state"] != start:	# unplugged or rebooted meanwhile
                    break
            code, text = run(argv, timeout)
            raw = text.encode()[:8000000]
            with open(os.path.join(d, name + ".txt"), "wb") as f:
                f.write(raw)
            useful = bool(text.strip()) and code not in (124, 127, 255)
            index.append({"name": name, "section": section, "label": label, "ok": useful, "code": code,
                          "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
            if useful:
                new = facts(name, text)
                if name == "devicetree":	# Android's own properties know better
                    new["Identità"] = {**new.get("Identità", {}), **got.get("Identità", {})}
                merge(got, new)
                priv.update(private(name, text))
                texts[name] = text
    finally:
        with open(os.path.join(d, "index.json"), "w") as f:
            json.dump({"state": start, "t": round(time.time()), "complete": len(index) == len(todo), "files": index}, f)
        with lock:
            c.pop("busy", None)
            merge(c["facts"], got)
            c.setdefault("private", {}).update(priv)
            c["drivers"] = drivers(texts) or c.get("drivers", [])
            if len(index) != len(todo) and start in c.get("done", []):
                c["done"].remove(start)	# interrupted: try again next time
            c["read"] = round(time.time())
            save(c)


def mask(text, card):
    s = card.get("serial", "")
    for x in {s, *card.get("private", {}).values()}:
        if len(x) >= 6:
            text = re.sub(re.escape(x), "<omesso>", text, flags=re.I)
    text = re.sub(r"(?im)^(.*\b(?:serial(?:no|number)?|imei|meid)\b\]?\s*:\s*).+$", r"\1<omesso>", text)
    text = re.sub(r"(?i)((?:serialno|imei)=)\S+", r"\1<omesso>", text)
    text = re.sub(r"(?<!\d)\d{15}(?!\d)", "<imei>", text)
    return re.sub(r"(?i)\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b", "<mac>", text)


def public(c):
    label, hint, readable = STATES[c["state"]]
    out = {k: c.get(k) for k in ("id", "name", "facts", "state", "port", "usb", "maker", "product", "speed", "tty",
                                 "net", "inferred", "since", "seen", "first", "read", "busy", "ssh", "drivers")}
    out["facts"] = {k: c["facts"][k] for k in SECTIONS if k in c["facts"]}
    s, who = c.get("serial", ""), c["facts"].get("Identità", {})
    p = c.get("pending")
    out["pending"] = p if p and time.time() - p["t"] < PROPOSAL_S else None
    out["running"] = (c.get("running") or {}).get("why", "")
    out["targets"] = targets(c)
    out.update(brand=who.get("Marca") or (c.get("maker", "") if c.get("maker") not in ("Google", "Android", "Linux") else ""),
               model=who.get("Modello", ""), codename=who.get("Nome in codice", ""), label=label, hint=hint, readable=readable, present=c["state"] != "assente",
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
            key = read(KEY + ".pub") if c.get("ssh") == "chiave" else ""
            done = [json.loads(x) for x in read(os.path.join(d, "writes.jsonl")).splitlines()[-30:]]
            return {"device": public(c), "key": key, "builds": builds(c), "writes": json.loads(mask(json.dumps(done[::-1], ensure_ascii=False), c)), "runs": runs, "history": [
                dict(h, label=STATES.get(h["state"], (h["state"],))[0]) for h in reversed(hist)]}
        if op == "file":
            r, n = str(q.get("run", "")), str(q.get("name", ""))
            if not re.fullmatch(r"\d{8}-\d{6}", r) or not re.fullmatch(r"[a-z]{1,30}", n):
                return {"error": "lettura non valida"}
            p = os.path.join(d, "recon", r, n + ".txt")
            return {"text": mask(read(p), c)[:300000]} if os.path.exists(p) else {"error": "lettura non trovata"}
        if op == "propose":
            return propose(c, str(q.get("cmd", "")), str(q.get("why", "")))
        if op == "decide":
            return decide(c, q.get("n"), q.get("ok") is True)
        if op == "boot":
            return go_to(c, "fastboot", str(q.get("name", "")) or "-")
        if op == "reboot":
            return go_to(c, str(q.get("name", "")))
        if op == "private":
            return {"private": {**({"Seriale USB": c["serial"]} if c.get("serial") else {}), **c.get("private", {})}}
        if op == "join":
            into = bench.get(str(q.get("into", "")))
            if not into or into is c or c.get("busy") or into.get("busy"):
                return {"error": "non si possono unire adesso"}
            if into["state"] != "assente" and c["state"] != "assente":
                return {"error": "sono collegati tutti e due: non è lo stesso telefono"}
            join(c, into)
            return {"device": public(into)}
        if op == "name":
            c["name"] = re.sub(r"[\x00-\x1f<>]", "", str(q.get("name", ""))).strip()[:40]
            save(c)
            return {"device": public(c)}
        if op == "recon":
            if c.get("busy"):
                return {"error": "lettura già in corso"}
            if not STATES[c["state"]][2]:
                return {"error": "in questo stato il telefono non si può leggere"}
            start_recon(c)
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
    if not os.path.exists(KEY):
        os.makedirs(os.path.dirname(KEY), exist_ok=True)
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "redev", "-f", KEY], 20)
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
