"""What redev.py reads from a phone, and the facts it takes out of it. Reads only.

Each reading: (section, file name, label, shell command). The commands run on
the phone, so they stick to what old toolboxes have; `R x` = as root if there is one.
"""
import re

SECTIONS = ["Identità", "Sistema", "Processore", "Memoria", "Schermo", "Batteria", "Sensori", "Radio", "Rete",
            "Fotocamere", "Audio", "Driver", "Avvio", "App", "Log"]
ROOT = "R() { if [ \"$(id -u 2>/dev/null)\" = 0 ] || id | grep -q 'uid=0'; then sh -c \"$1\"; else su -c \"$1\" 2>/dev/null || sh -c \"$1\"; fi; }; "
CAT = "for f in %s; do [ -f \"$f\" ] && echo \"$f: $(cat \"$f\" 2>/dev/null)\"; done"
POWER = "for d in /sys/class/power_supply/*; do echo \"== $d\"; cat $d/uevent 2>/dev/null; done"
THERMAL = "for z in /sys/class/thermal/thermal_zone*; do echo \"$(cat $z/type 2>/dev/null) $(cat $z/temp 2>/dev/null)\"; done"
BUSES = ("for b in i2c spi platform sdio mmc usb pci slimbus soundwire iio; do for d in /sys/bus/$b/devices/*; do [ -e \"$d\" ] || continue; "
         "l=$(ls -l $d/driver 2>/dev/null); echo \"$b ${d##*/} name=$(cat $d/name 2>/dev/null) driver=${l##*/}\"; done; done")
CPUFREQ = CAT % ("/sys/devices/system/cpu/cpu*/cpufreq/cpuinfo_m*_freq /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor "
                 "/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq /sys/devices/system/cpu/online /sys/devices/system/cpu/possible")
DT = "cat /proc/device-tree/model 2>/dev/null; echo; tr '\\0' '\\n' < /proc/device-tree/compatible 2>/dev/null"
CONFIG = "zcat /proc/config.gz 2>/dev/null || gzip -dc /proc/config.gz 2>/dev/null"
PSTORE = "R 'for f in /sys/fs/pstore/* /proc/last_kmsg; do [ -f $f ] && echo == $f && cat $f; done'"

COMMON = [
    ("Processore", "cpu", "Processore", "cat /proc/cpuinfo"),
    ("Processore", "frequenze", "Frequenze", CPUFREQ),
    ("Memoria", "memoria", "Memoria RAM", "cat /proc/meminfo"),
    ("Memoria", "spazio", "Spazio e file system", "df -h 2>/dev/null || df; cat /proc/mounts"),
    ("Batteria", "alimentazione", "Alimentazione", POWER),
    ("Batteria", "temperature", "Temperature", THERMAL),
    ("Audio", "schedeaudio", "Schede audio", "cat /proc/asound/cards /proc/asound/pcm 2>/dev/null"),
    ("Driver", "bus", "Dispositivi e driver agganciati", BUSES),
    ("Driver", "moduli", "Moduli caricati", "lsmod 2>/dev/null || cat /proc/modules"),
    ("Driver", "ingressi", "Tasti e tocco", "cat /proc/bus/input/devices"),
    ("Driver", "interrupt", "Interrupt", "cat /proc/interrupts"),
    ("Driver", "regolatori", "Alimentatori interni", "R 'cat /sys/kernel/debug/regulator/regulator_summary'; for r in /sys/class/regulator/*; do echo \"$(cat $r/name 2>/dev/null) $(cat $r/state 2>/dev/null) $(cat $r/microvolts 2>/dev/null)\"; done"),
    ("Driver", "devicetree", "Modello e device tree", DT),
    ("Avvio", "cmdline", "Riga di avvio", "R 'cat /proc/cmdline'"),
    ("Avvio", "config", "Configurazione del kernel", CONFIG),
    ("Avvio", "kernel", "Kernel", "uname -a; cat /proc/version"),
    ("Log", "dmesg", "Messaggi del kernel", "R dmesg"),
    ("Log", "crash", "Ultimo crash", PSTORE),
]
ANDROID = [
    ("Identità", "proprieta", "Proprietà di sistema", "getprop"),
    ("Identità", "imei", "Codici IMEI", "dumpsys iphonesubinfo 2>/dev/null; for i in 1 3 4; do service call iphonesubinfo $i 2>/dev/null; done"),
    ("Sistema", "utente", "Utente e root", "id; echo root: $(su -c id 2>/dev/null || su 0 id 2>/dev/null); getenforce 2>/dev/null; uptime"),
    ("Sistema", "servizi", "Servizi attivi", "service list; ps -A 2>/dev/null || ps"),
    ("Memoria", "partizioni", "Partizioni", "cat /proc/partitions; for d in /dev/block/bootdevice/by-name /dev/block/platform/*/by-name /dev/block/platform/*/*/by-name; do [ -d $d ] && R \"ls -l $d\"; done"),
    ("Schermo", "schermo", "Schermo", "wm size 2>/dev/null; wm density 2>/dev/null; dumpsys display | head -120"),
    ("Schermo", "grafica", "Grafica", "dumpsys SurfaceFlinger | head -150"),
    ("Batteria", "batteria", "Batteria", "dumpsys battery"),
    ("Sensori", "sensori", "Sensori", "dumpsys sensorservice | head -200"),
    ("Radio", "telefonia", "Telefonia e SIM", "dumpsys telephony.registry | head -120"),
    ("Rete", "wifi", "Wi-Fi", "dumpsys wifi | head -120"),
    ("Rete", "bluetooth", "Bluetooth", "dumpsys bluetooth_manager | head -80"),
    ("Rete", "interfacce", "Interfacce di rete", "ip addr 2>/dev/null || netcfg"),
    ("Fotocamere", "fotocamere", "Fotocamere", "dumpsys media.camera | head -200"),
    ("Audio", "audio", "Audio di Android", "dumpsys media.audio_policy | head -120"),
    ("App", "app", "App installate", "pm list packages -f"),
    ("Log", "logcat", "Log di Android", "logcat -d -t 3000 2>/dev/null || logcat -d | tail -3000"),
] + COMMON
LINUX = [
    ("Identità", "sistema", "Sistema operativo", "cat /etc/os-release; hostname"),
    ("Sistema", "utente", "Utente e carico", "id; uptime; systemctl --failed --no-pager --no-legend 2>/dev/null || rc-status -a 2>/dev/null"),
    ("Sistema", "processi", "Processi", "ps aux 2>/dev/null || ps"),
    ("Memoria", "partizioni", "Dischi e partizioni", "cat /proc/partitions; ls -l /dev/disk/by-partlabel 2>/dev/null; lsblk 2>/dev/null"),
    ("Schermo", "schermo", "Schermo", "for c in /sys/class/drm/card*-*; do echo \"${c##*/} $(cat $c/status 2>/dev/null) $(head -1 $c/modes 2>/dev/null)\"; done; " + CAT % "/sys/class/backlight/*/*brightness"),
    ("Sensori", "sensori", "Sensori", CAT % "/sys/bus/iio/devices/*/name"),
    ("Radio", "modem", "Modem", "mmcli -L 2>/dev/null && mmcli -m any 2>/dev/null; ls -l /dev/wwan* /dev/cdc-wdm* 2>/dev/null; " + CAT % "/sys/class/remoteproc/*/name /sys/class/remoteproc/*/state"),
    ("Rete", "interfacce", "Interfacce di rete", "ip addr; for r in /sys/class/rfkill/*; do echo \"$(cat $r/name) $(cat $r/type) soft=$(cat $r/soft) hard=$(cat $r/hard)\"; done"),
    ("Fotocamere", "fotocamere", "Fotocamere", CAT % "/sys/class/video4linux/*/name"),
    ("App", "app", "Pacchetti installati", "pacman -Q 2>/dev/null || dpkg-query -W 2>/dev/null || apk info -v 2>/dev/null"),
    ("Log", "journal", "Diario di sistema", "journalctl -b -n 1500 --no-pager 2>/dev/null || tail -1500 /var/log/messages"),
] + COMMON


def facts(name, text):
    """{section: {label: value}} from one reading, for the card."""
    out = {}

    def put(sec, label, value):
        value = re.sub(r"\s+", " ", str(value or "")).strip()
        if value and value not in ("unknown", "null", "0x0"):
            out.setdefault(sec, {})[label] = value[:120]

    def grab(sec, label, pat, fmt="%s"):
        m = re.search(pat, text)
        if m and m.group(1).strip():
            put(sec, label, fmt % m.group(1).strip())

    if name == "proprieta":
        for sec, label, *keys in (
                ("Identità", "Marca", "ro.product.manufacturer", "ro.product.brand"), ("Identità", "Modello", "ro.product.model"),
                ("Identità", "Nome in codice", "ro.product.device", "ro.build.product"), ("Processore", "Piattaforma", "ro.board.platform"),
                ("Processore", "Chip", "ro.soc.model", "ro.hardware"), ("Processore", "Architettura", "ro.product.cpu.abi"),
                ("Sistema", "Android", "ro.build.version.release"), ("Sistema", "Livello API", "ro.build.version.sdk"),
                ("Sistema", "Patch di sicurezza", "ro.build.version.security_patch"), ("Sistema", "Build", "ro.build.display.id"),
                ("Sistema", "Tipo di build", "ro.build.type"), ("Sistema", "Lingua", "persist.sys.locale", "ro.product.locale"),
                ("Radio", "Baseband", "gsm.version.baseband"), ("Radio", "Operatore", "gsm.operator.alpha"),
                ("Radio", "Stato SIM", "gsm.sim.state"), ("Radio", "Rete", "gsm.network.type"),
                ("Schermo", "Densità", "ro.sf.lcd_density"), ("Avvio", "Bootloader", "ro.bootloader", "ro.boot.bootloader"),
                ("Avvio", "Avvio verificato", "ro.boot.verifiedbootstate"), ("Avvio", "Bootloader bloccato", "ro.boot.flash.locked"),
                ("Avvio", "Cifratura", "ro.crypto.state"), ("Avvio", "Manomissione (Knox)", "ro.boot.warranty_bit", "ro.warranty_bit")):
            for k in keys:
                grab(sec, label, r"\[%s\]: \[(.*?)\]" % re.escape(k))
                if label in out.get(sec, {}):
                    break
        for sec, label in (("Avvio", "Bootloader bloccato"), ("Avvio", "Manomissione (Knox)")):
            v = out.get(sec, {}).get(label)
            if v in ("0", "1"):
                out[sec][label] = "sì" if v == "1" else "no"
    elif name == "sistema":
        grab("Sistema", "Sistema", r'(?m)^PRETTY_NAME="?(.*?)"?$')
    elif name == "utente":
        root = re.search(r"uid=0", text)
        put("Sistema", "Root", "sì" if root else "no")
        grab("Sistema", "SELinux", r"(?m)^(Enforcing|Permissive|Disabled)$")
        grab("Sistema", "Acceso da", r"up\s+(.*?),\s+(?:\d+ user|load)")
        grab("Sistema", "Carico", r"load averages?:\s*(.*)")
        bad = re.findall(r"(?m)^\W*(\S+\.service)\s+loaded\s+failed", text)
        if "load average" in text:
            put("Sistema", "Servizi falliti", ", ".join(bad) or "nessuno")
    elif name == "kernel":
        grab("Avvio", "Kernel", r"Linux \S+ (\S+)")
        grab("Avvio", "Compilato", r"#\S+ (?:SMP )?(?:PREEMPT\S* )?(.*20\d\d)")
    elif name == "cpu":
        n = len(re.findall(r"(?m)^processor\s*:", text))
        put("Processore", "Core attivi", n or "")
        grab("Processore", "Hardware", r"(?m)^Hardware\s*:\s*(.*)")
        parts = {"0xc09": "Cortex-A9", "0xc07": "Cortex-A7", "0xc0f": "Cortex-A15", "0xd03": "Cortex-A53", "0xd07": "Cortex-A57",
                 "0xd08": "Cortex-A72", "0xd09": "Cortex-A73", "0xd0a": "Cortex-A75", "0xd05": "Cortex-A55", "0xd0b": "Cortex-A76",
                 "0xd0d": "Cortex-A77", "0xd41": "Cortex-A78", "0xd44": "Cortex-X1", "0xd46": "Cortex-A510", "0xd47": "Cortex-A710"}
        found = [parts.get(p, p) for p in re.findall(r"(?m)^CPU part\s*:\s*(\S+)", text)]
        put("Processore", "Tipo di core", ", ".join("%d × %s" % (found.count(p), p) for p in dict.fromkeys(found)))
    elif name == "frequenze":
        top = [int(x) for x in re.findall(r"cpuinfo_max_freq: (\d+)", text)]
        if top:
            put("Processore", "Frequenza massima", "%d MHz" % (max(top) // 1000))
        grab("Processore", "Governatore", r"scaling_governor: (\S+)")
        grab("Processore", "Core in uso", r"cpu/online: (\S+)")
    elif name == "memoria":
        m = re.search(r"MemTotal:\s*(\d+)", text)
        a = re.search(r"MemAvailable:\s*(\d+)", text)
        if m:
            put("Memoria", "RAM", "%.1f GB" % (int(m.group(1)) / 1048576))
        if a:
            put("Memoria", "RAM libera", "%d MB" % (int(a.group(1)) // 1024))
    elif name == "spazio":
        for label, mount in (("Dati", "/data"), ("Sistema", "/system"), ("Radice", "/"), ("Home", "/home")):
            m = re.search(r"(?m)^\S+\s+(\S+)\s+(\S+)\s+(\S+)\s+(?:\d+%%\s+)?%s$" % re.escape(mount), text)
            if m:
                put("Memoria", label, "%s, liberi %s" % (m.group(1), m.group(3)))
    elif name == "partizioni":
        m = re.search(r"(?m)^\s*\d+\s+0\s+(\d+)\s+mmcblk0$", text)
        if m:
            put("Memoria", "Memoria interna", "%.1f GB" % (int(m.group(1)) * 1024 / 1e9))
        put("Memoria", "Partizioni", len(set(re.findall(r"mmcblk0p\d+|sd[a-f]\d+", text))) or "")
    elif name == "schermo":
        grab("Schermo", "Risoluzione", r"Physical size: (\S+)")
        grab("Schermo", "Densità", r"Physical density: (\d+)", "%s dpi")
        grab("Schermo", "Aggiornamento", r"fps=([\d.]+)", "%s Hz")
        grab("Schermo", "Pannello", r"(?m)^\S+ connected (\S+)")
        grab("Schermo", "Luminosità", r"/brightness: (\d+)")
    elif name == "grafica":
        grab("Schermo", "GPU", r"GLES: (.*)")
    elif name == "batteria":
        health = {"2": "buona", "3": "surriscaldata", "4": "esaurita", "5": "sovratensione", "6": "guasta", "7": "fredda"}
        state = {"2": "in carica", "3": "in uso", "4": "non in carica", "5": "carica"}
        grab("Batteria", "Livello", r"(?m)^\s*level: (\d+)", "%s%%")
        for label, key, words in (("Salute", "health", health), ("Stato", "status", state)):
            m = re.search(r"(?m)^\s*%s: (\d+)" % key, text)
            if m:
                put("Batteria", label, words.get(m.group(1), "sconosciuta"))
        m = re.search(r"(?m)^\s*temperature: (-?\d+)", text)
        if m:
            put("Batteria", "Temperatura", "%.1f °C" % (int(m.group(1)) / 10))
        grab("Batteria", "Tensione", r"(?m)^\s*voltage: (\d{4})\b", "%s mV")
        grab("Batteria", "Tecnologia", r"(?m)^\s*technology: (\S+)")
    elif name == "alimentazione":
        for part in text.split("== ")[1:]:
            v = dict(re.findall(r"(?m)^POWER_SUPPLY_(\w+)=(.*)$", part))
            if v.get("TYPE", "").lower() == "battery" or "battery" in part.split("\n", 1)[0].lower():
                put("Batteria", "Livello", v.get("CAPACITY") and v["CAPACITY"] + "%")
                put("Batteria", "Stato", {"Charging": "in carica", "Discharging": "in uso", "Full": "carica", "Not charging": "non in carica"}.get(v.get("STATUS"), ""))
                put("Batteria", "Salute", {"Good": "buona", "Dead": "esaurita", "Overheat": "surriscaldata", "Cold": "fredda"}.get(v.get("HEALTH"), ""))
                put("Batteria", "Cicli di carica", v.get("CYCLE_COUNT") if v.get("CYCLE_COUNT", "0") != "0" else "")
                for key, label, div, unit in (("VOLTAGE_NOW", "Tensione", 1000, "mV"), ("CURRENT_NOW", "Corrente", 1000, "mA"),
                                              ("CHARGE_FULL", "Capacità attuale", 1000, "mAh"), ("CHARGE_FULL_DESIGN", "Capacità di fabbrica", 1000, "mAh"),
                                              ("TEMP", "Temperatura", 10, "°C")):
                    if re.fullmatch(r"-?\d+", v.get(key, "")) and int(v[key]):
                        n = int(v[key]) / div
                        put("Batteria", label, ("%.1f %s" if unit == "°C" else "%d %s") % (n, unit))
    elif name == "temperature":
        t = [(int(b) / (1000 if abs(int(b)) > 1000 else 10 if abs(int(b)) > 200 else 1), a) for a, b in re.findall(r"(?m)^(\S+) (-?\d+)$", text)]
        t = [x for x in t if 5 < x[0] < 150]
        if t:
            put("Batteria", "Punto più caldo", "%.0f °C (%s)" % max(t))
    elif name == "sensori":
        names = re.findall(r"(?m)^(?:0x[0-9a-f]+\)\s*)?(.+?)\s*\|\s*.+\|", text) or re.findall(r"/name: (.+)", text)
        names = list(dict.fromkeys(n.strip() for n in names))
        put("Sensori", "Sensori", len(names) or "")
        for i, n in enumerate(names[:16], 1):
            put("Sensori", "Sensore %d" % i, n)
    elif name == "interfacce":
        for i, st in re.findall(r"(?m)^\d+: (\S+?)[:@].*?state (\w+)", text):
            if i != "lo" and not i.startswith(("rmnet", "dummy", "ip6", "sit", "p2p")):
                put("Rete", i, {"UP": "attiva", "DOWN": "spenta"}.get(st, st.lower()))
        for n, kind, soft in re.findall(r"(?m)^(\S+) (wlan|bluetooth) soft=(\d)", text):
            put("Rete", {"wlan": "Wi-Fi", "bluetooth": "Bluetooth"}[kind], "spento" if soft == "1" else "acceso")
    elif name == "fotocamere":
        n = re.search(r"Number of (?:normal )?camera(?: device)?s:\s*(\d+)", text)
        put("Fotocamere", "Fotocamere", n.group(1) if n else len(re.findall(r"/name: ", text)) or "")
    elif name == "schedeaudio":
        for i, n in re.findall(r"(?m)^\s*(\d+) \[.*?\]: (.*)", text):
            put("Audio", "Scheda " + i, n)
    elif name == "bus":
        rows = re.findall(r"(?m)^(\S+) (\S+) name=(.*?) driver=(\S*)$", text)
        real = [r for r in rows if r[0] in ("i2c", "spi", "slimbus", "sdio", "mmc", "pci")]
        put("Driver", "Dispositivi con driver", sum(bool(r[3]) for r in rows) or "")
        for b in ("i2c", "spi", "pci", "slimbus"):
            names = [(r[2] or r[1]) + ("" if r[3] else " (senza driver)") for r in real if r[0] == b and not r[1].startswith(("i2c-", "spi"))]
            put("Driver", "Bus " + b.upper(), ", ".join(names))
    elif name == "moduli":
        put("Driver", "Moduli", len([x for x in text.splitlines() if x.strip() and not x.startswith("Module")]) or "nessuno")
    elif name == "ingressi":
        put("Driver", "Ingressi", ", ".join(re.findall(r'N: Name="(.*?)"', text)))
    elif name == "devicetree":
        put("Identità", "Scheda", text.split("\n", 1)[0].strip("\0"))
        m = re.match(r"([\w-]+),([\w-]+)", text.split("\n", 2)[1] if "\n" in text else "")
        if m:	# a phone without Android properties
            put("Identità", "Marca", m.group(1))
            put("Identità", "Nome in codice", m.group(2))
        put("Processore", "Compatibile", ", ".join(x for x in text.split("\n")[1:] if x.strip()))
    elif name == "config" and "CONFIG_" in text:
        on = lambda k: "sì" if re.search(r"(?m)^%s=[ym]" % k, text) else "no"	# noqa: E731
        put("Avvio", "Avvio di un kernel dalla RAM (kexec)", on("CONFIG_KEXEC(?:_FILE)?"))
        put("Avvio", "Log dopo un crash (pstore)", on("CONFIG_PSTORE_RAM"))
        put("Avvio", "Moduli del kernel", on("CONFIG_MODULES"))
    elif name == "modem":
        for n, st in re.findall(r"remoteproc\d+/name: (\S+)", text) and re.findall(r"/name: (\S+)\n?.*?/state: (\S+)", text, re.S) or []:
            put("Radio", n, st)
    elif name == "app":
        put("App", "Installate", len([x for x in text.splitlines() if x.strip()]) or "")
        put("App", "Aggiunte dall'utente", len(re.findall(r"package:/data/", text)) or "")
    elif name == "crash":
        put("Log", "Ultimo crash", "registrato" if "== /" in text else "nessuna traccia")
        grab("Log", "Motivo", r"(Kernel panic - not syncing: .*|Unable to handle kernel .*)")
    elif name == "variabili":
        grab("Processore", "Piattaforma", r"(?m)product:\s*(\S+)")
        grab("Avvio", "Bootloader", r"version-bootloader:[ \t]*(\S+)")
        grab("Radio", "Baseband", r"version-baseband:[ \t]*(\S+)")
        grab("Batteria", "Tensione", r"battery-voltage:[ \t]*(\d+)", "%s mV")
        m = re.search(r"partition-size:userdata:\s*(0x[0-9a-fA-F]+)", text)
        if m:
            put("Memoria", "Spazio dati", "%.1f GB" % (int(m.group(1), 16) / 1e9))
    elif name == "bootloader":
        for label, key in (("Bootloader bloccato", "unlocked"), ("Manomissione", "tampered")):
            m = re.search(r"Device %s:\s*(\w+)" % key, text)
            if m:
                yes = m.group(1) == "true"
                put("Avvio", label, "sì" if yes != (key == "unlocked") else "no")
    return out


def private(name, text):
    """Identifiers shown only to the owner, on request: never to agents."""
    out = {}
    if name == "proprieta":
        for k in ("ro.serialno", "ril.serialnumber"):
            m = re.search(r"\[%s\]: \[(.+?)\]" % re.escape(k), text)
            if m:
                out["Seriale" if k == "ro.serialno" else "Seriale di fabbrica"] = m.group(1)
    if name == "imei":
        blocks, found = re.split(r"(?=Result: Parcel)", text), re.findall(r"Device ID = (\d{14,16})", text)
        found += ["".join(re.findall(r"\d", "".join(re.findall(r"'(.*?)'", b)))) for b in blocks]
        for i, x in enumerate(dict.fromkeys(x for x in found if re.fullmatch(r"\d{15}", x)), 1):
            out["IMEI %d" % i] = x
    if name == "interfacce":
        for i, mac in re.findall(r"(?ms)^\d+: (wlan\d|\bhci\d|wl\S+?|eth\d)[:@].*?link/ether (\S+)", text):
            out["MAC " + i] = mac
    if name == "cmdline":
        m = re.search(r"androidboot\.serialno=(\S+)", text)
        if m:
            out["Seriale"] = m.group(1)
    return out


# component: (label, driver bound on a bus, input name, name of an unbound device)
PARTS = {
    "schermo": ("Schermo", r"mdss|mdp|dsi|drm|fimd|panel|dpu|s6e|ili9", "", r"mdss|dsi|panel|display"),
    "gpu": ("Grafica 3D", r"adreno|msm_gpu|a[3-7]xx|kgsl|mali|lima|panfrost|panthor|pvr|etnaviv", "", r"gpu|mali|kgsl"),
    "tocco": ("Tocco", r"rmi4|synaptics|atmel_mxt|mxt|goodix|ft[56]\w+|himax|nvt|qt602240|melfas|stmfts|zinitix", r"touch|synaptics|goodix|mxt", r"touch|rmi4|qt602240"),
    "tasti": ("Tasti", r"gpio-keys|pwrkey|gpio_keys", r"keys|pwrkey|power", ""),
    "wifi": ("Wi-Fi", r"ath\d+k|brcmf|bcmdhd|dhd|wcn36|wlan|mt76|rtw|cnss", "", r"wlan|wifi|bcmdhd"),
    "bluetooth": ("Bluetooth", r"\bhci_|bluetooth|btqca|btbcm|qca-?bt", "", r"bluetooth"),
    "modem": ("Modem", r"q6v5-mss|modem|bam-dmux|\bipa\b|cp_booster|mdm", "", r"modem|mss"),
    "audio": ("Audio", r"q6asm|q6afe|snd|wcd\d+|sbc|codec|tfa98|max98|mc1n2|wm8", "", r"codec|audio|wcd|tfa98|sound"),
    "fotocamere": ("Fotocamere", r"camss|cci|imx\d+|ov\d+|s5k|m5mo|fimc|msm_cam", "", r"camera|imx\d+|ov\d{4}|s5k|m5mo"),
    "sensori": ("Sensori", r"smgr|bmi\d|bma\d|lsm\d|lis\d|k3dh|k3g|ak\d{4}|ak8|cm\d{4}|mpu\d|tmd|ltr", r"accel|gyro|prox", r"accel|gyro|magn|ak\d{4}|k3"),
    "batteria": ("Batteria e carica", r"battery|charger|fuel|smb\w*|max17\d+|max8997|bq\d+|qpnp-(?:fg|smb)", "", r"charger|battery|max17\d+|bq\d+"),
    "vibrazione": ("Vibrazione", r"haptic|vibr|drv26|isa1200", r"haptic|vibr", r"haptic|vibr"),
    "impronte": ("Impronte", r"fpc|fingerprint|\bgf_|silead|et5", r"fpc|finger", r"fpc|fingerprint"),
    "nfc": ("NFC", r"nfc|pn5\d+|nxp-nci|s3fwrn", "", r"nfc|pn5\d+"),
    "luci": ("Luci e LED", r"lpg|\bleds?|wled|flash", "", r"\bleds?\b|flash"),
    "memoria": ("Memoria interna", r"sdhci|mmcblk|ufs|dw_mmc", "", ""),
    "termica": ("Temperature", r"tsens|thermal|tmu", "", r"tsens|temp-alarm|tmu"),
}


def drivers(t):
    """State of every component from the readings {name: text}. It tells whether a driver is attached and
    what the system gets out of it, not whether it works well: only a person holding the phone knows that."""
    rows = [(b, d, n, k) for b, d, n, k in re.findall(r"(?m)^(\S+) (\S+) name=(.*?) driver=(\S*)$", t.get("bus", ""))]
    if not rows:
        return []
    keys = re.findall(r'N: Name="(.*?)"', t.get("ingressi", ""))
    has = lambda n, pat: bool(re.search(pat, t.get(n, "")))	# noqa: E731
    seen = {	# what userspace gets: True, False, or None when these readings cannot tell
        "schermo": has("schermo", r" connected|Physical size") or None, "wifi": has("interfacce", r"(?m)^\d+: wl|^\S+ wlan soft"),
        "gpu": None if "grafica" not in t else has("grafica", r"GLES: (?!.*(?:SwiftShader|llvmpipe|PixelFlinger))"),
        "bluetooth": has("interfacce", r"\S+ bluetooth soft") or (True if has("bluetooth", r"(?i)address|enabled: true|state: ON") else None if "bluetooth" in t else False),
        "modem": has("modem", r"Modem/|state: running") or has("proprieta", r"gsm.version.baseband\]: \[\w") or None,
        "audio": has("schedeaudio", r"(?m)^\s*\d+ \["), "sensori": has("sensori", r"name: |\|"),
        "fotocamere": has("fotocamere", r"name: |Number of (?:normal )?camera(?: device)?s:\s*[1-9]"),
        "batteria": has("alimentazione", r"POWER_SUPPLY_CAPACITY=") or has("batteria", r"level: \d"), "memoria": has("partizioni", r"mmcblk|sd[a-f]"),
        "termica": has("temperature", r"(?m)^\S+ -?\d+$")}
    out = []
    for key, (label, drv, inp, dev) in PARTS.items():
        bound = list(dict.fromkeys(k for b, d, n, k in rows if k and re.search(drv, k, re.I)))
        loose = list(dict.fromkeys((n or d) for b, d, n, k in rows if not k and b != "iio" and dev and re.search(dev, d + " " + n, re.I)))
        ins = [k for k in keys if inp and re.search(inp, k, re.I)]
        got = seen.get(key, True if ins else None)
        state = "attivo" if (bound or ins) and got is not False or got and not loose else "parziale" if bound or got else "manca"
        if state == "attivo" and loose:
            state = "parziale"
        why = "driver: " + ", ".join(bound[:6]) if bound else "nessun driver riconosciuto"
        if ins:
            why += "; ingressi: " + ", ".join(ins[:3])
        if got is False:
            why += "; il sistema non lo vede"
        if loose:
            why += "; senza driver: " + ", ".join(loose[:4])
        out.append({"key": key, "name": label, "state": state, "why": why})
    cores = lambda k: sum(int(b or a) - int(a) + 1 for a, b in re.findall(r"(\d+)(?:-(\d+))?", (re.search(r"cpu/%s: (\S+)" % k, t.get("frequenze", "")) or [0, ""])[1]))	# noqa: E731
    on, all_ = cores("online"), cores("possible")
    gov = has("frequenze", r"scaling_governor")
    out.append({"key": "processore", "name": "Processore", "state": "attivo" if gov and on >= all_ else "parziale",
                "why": "%s core accesi su %s previsti da questo kernel; " % (on or "?", all_ or "?") + ("frequenza regolata" if gov else "frequenza fissa: manca il driver che la regola")})
    return out
