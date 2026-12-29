#!/usr/bin/env python3
"""redev.py against a fake /sys, with fake adb and fastboot.

  python3 tests/test_redev.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

TMP = tempfile.mkdtemp()
os.environ.update(REDEV_SYS=TMP + "/sys", REDEV_DEV=TMP + "/dev", REDEV_DATA=TMP + "/data",
                  PATH=TMP + "/bin:" + os.environ["PATH"])
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import redev  # noqa: E402

SERIAL = "a1b2c3d4"


def put(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


def plug(port, num, usb, iface, serial=SERIAL, mode=0o600, cls="00"):
    d = TMP + "/sys/" + port
    for k, v in dict(busnum="1", devnum=str(num), bDeviceClass=cls, idVendor=usb[:4], idProduct=usb[5:],
                     serial=serial, product="Android", manufacturer="Google", speed="480").items():
        put(d + "/" + k, v)
    for k, v in zip(("Class", "SubClass", "Protocol"), iface.split("/")):
        put("%s/%s:1.0/bInterface%s" % (d, port, k), v)
    put(TMP + "/dev/001/%03d" % num, "", mode)


def unplug(port):
    shutil.rmtree(TMP + "/sys/" + port)


class Redev(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(TMP)
        os.makedirs(TMP + "/sys")
        os.makedirs(redev.CARDS)
        redev.bench.clear()
        redev.ports.clear()
        redev.hints.clear()
        put(TMP + "/bin/lsusb", "#!/bin/sh\necho iSerial 3 %s\n" % SERIAL, 0o755)
        put(TMP + "/bin/fastboot", "#!/bin/sh\necho \"$@\" >> %s/calls\ncase \"$*\" in *getvar*) echo '(bootloader) product:msm8994'"
            "; echo '(bootloader) serial:%s'; echo '(bootloader) partition-size:userdata: 0xdbf7fbe00';;"
            " *) echo 'Device unlocked: true';; esac\n" % (TMP, SERIAL), 0o755)
        put(TMP + "/bin/adb", "#!/bin/sh\necho 'List of devices attached'; echo '%s unauthorized usb:1-4 transport_id:1'\n" % SERIAL, 0o755)

    def one(self):
        return redev.answer({"op": "list"})["devices"][0]

    def test_only_writable_nodes(self):
        plug("1-3", 3, "3151:4011", "03/01/01", mode=0o400)	# the server's keyboard
        plug("1-2", 2, "14cd:8601", "09/00/00", cls="09")	# a hub
        redev.tick()
        self.assertEqual(redev.answer({"op": "list"})["devices"], [] if os.getuid() else redev.answer({"op": "list"})["devices"])

    def test_same_phone_across_states(self):
        t = time.time()
        plug("1-4", 8, "18d1:d00d", "ff/42/03")
        redev.tick(t)
        first = self.one()
        self.assertEqual((first["state"], first["inferred"], first["serial"]), ("fastboot", False, "…c3d4"))
        unplug("1-4")
        redev.tick(t + 5)
        self.assertEqual(self.one()["state"], "assente")
        plug("1-4", 9, "05c6:900e", "ff/ff/ff", serial="")	# crash: no serial, same port
        redev.tick(t + 10)
        c = self.one()
        self.assertEqual((c["id"], c["state"], c["inferred"]), (first["id"], "crash", True))
        unplug("1-4")
        redev.tick(t + 12)
        plug("1-4", 10, "05c6:9008", "ff/ff/ff", serial="")	# much later: could be another phone
        redev.tick(t + 12 + redev.SAME_PORT_S + 5)
        self.assertEqual(self.one()["id"], "porta-1_4")
        self.assertEqual([h["state"] for h in redev.answer({"op": "device", "id": first["id"]})["history"]],
                         ["assente", "crash", "assente", "fastboot"])

    def test_reading_is_masked_and_read_only(self):
        plug("1-4", 8, "18d1:d00d", "ff/42/03")
        redev.tick()
        i = self.one()["id"]
        self.assertIn("device", redev.answer({"op": "recon", "id": i}))
        for _ in range(100):
            if not self.one()["busy"]:
                break
            time.sleep(0.05)
        c = self.one()
        self.assertEqual((c["facts"]["Processore"]["Piattaforma"], c["facts"]["Avvio"]["Bootloader bloccato"], c["facts"]["Memoria"]["Spazio dati"]),
                         ("msm8994", "no", "59.0 GB"))
        self.assertEqual(redev.answer({"op": "private", "id": i}), {"private": {"Seriale USB": SERIAL}})
        d = redev.answer({"op": "device", "id": i})
        run = d["runs"][0]
        self.assertTrue(run["complete"])
        for f in run["files"]:
            self.assertNotIn(SERIAL, redev.answer({"op": "file", "id": i, "run": run["run"], "name": f["name"]})["text"])
        self.assertNotIn(SERIAL, json.dumps([d, c]))
        with open(TMP + "/calls") as f:
            self.assertEqual(f.read().splitlines(), ["-s usb:1-4 getvar all", "-s usb:1-4 oem device-info"])

    def test_unauthorized_adb_and_bad_requests(self):
        plug("1-4", 8, "18d1:4ee7", "ff/42/01")
        redev.tick()
        c = self.one()
        self.assertEqual((c["state"], c["readable"]), ("non-autorizzato", False))
        self.assertIn("error", redev.answer({"op": "recon", "id": c["id"]}))
        for q in ({"op": "device", "id": "../.."}, {"op": "x", "id": c["id"]},
                  {"op": "file", "id": c["id"], "run": "../../x", "name": "card"}):
            self.assertIn("error", redev.answer(q))

    def wait(self, i):
        for _ in range(200):
            if not redev.bench[i].get("busy"):
                return
            time.sleep(0.05)
        self.fail("lettura mai finita")

    def test_new_phone_is_read_once_by_itself(self):
        put(TMP + "/bin/adb", """#!/bin/sh
case "$*" in devices*) echo 'List'; echo '%s device usb:1-4 model:X';;
*getprop*) echo '[ro.product.manufacturer]: [samsung]'; echo '[ro.product.model]: [GT-I9100]'; echo '[ro.serialno]: [%s]';;
*iphonesubinfo*) echo "Device ID = 351234567890123";;
*config.gz*) echo CONFIG_KEXEC=y;; esac
""" % (SERIAL, SERIAL), 0o755)
        plug("1-4", 8, "18d1:4ee7", "ff/42/01")
        t = time.time()
        redev.tick(t)
        redev.tick(t + 5)
        self.assertEqual(redev.answer({"op": "device", "id": self.one()["id"]})["runs"], [])	# not yet still
        redev.tick(t + 20)
        i = self.one()["id"]
        self.wait(i)
        redev.tick(t + 60)
        self.wait(i)
        d = redev.answer({"op": "device", "id": i})
        self.assertEqual(len(d["runs"]), 1)	# once
        self.assertEqual((d["device"]["brand"], d["device"]["model"]), ("samsung", "GT-I9100"))
        self.assertEqual(d["device"]["facts"]["Avvio"]["Avvio di un kernel dalla RAM (kexec)"], "sì")
        self.assertEqual(redev.answer({"op": "private", "id": i})["private"]["IMEI 1"], "351234567890123")
        out = json.dumps(d) + "".join(redev.answer({"op": "file", "id": i, "run": d["runs"][0]["run"], "name": x["name"]})["text"] for x in d["runs"][0]["files"])
        self.assertNotIn("351234567890123", out)
        self.assertNotIn(SERIAL, out)

    def test_join(self):
        t = time.time()
        plug("1-4", 8, "18d1:d00d", "ff/42/03")
        redev.tick(t)
        phone = self.one()["id"]
        unplug("1-4")
        redev.tick(t + 1)
        plug("1-6", 9, "18d1:d002", "02/0d/00", serial="op2boot")	# its Linux, elsewhere: no serial
        os.makedirs(TMP + "/sys/1-6/1-6:1.0/net/enx0200")
        redev.tick(t + 2)
        self.assertIn("error", redev.answer({"op": "join", "id": phone, "into": phone}))
        self.assertEqual(redev.answer({"op": "join", "id": "porta-1_6", "into": phone})["device"]["state"], "gadget")
        unplug("1-6")
        redev.tick(t + 3)
        plug("1-7", 10, "18d1:d002", "02/0d/00", serial="op2boot")	# known by its network from now on, on any port
        os.makedirs(TMP + "/sys/1-7/1-7:1.0/net/enx0200")
        redev.tick(t + 4000)
        ds = redev.answer({"op": "list"})["devices"]
        self.assertEqual([(d["id"], d["inferred"]) for d in ds], [(phone, False)])

    def test_change_needs_a_yes(self):
        put(TMP + "/bin/adb", "#!/bin/sh\ncase \"$*\" in devices*) echo List; echo '%s device usb:1-4 x';; *) echo \"$@\" >> %s/calls; echo fatto %s;; esac\n" % (SERIAL, TMP, SERIAL), 0o755)
        plug("1-4", 8, "18d1:4ee7", "ff/42/01")
        redev.tick()
        i = self.one()["id"]
        for bad in ("", "dd if=x of=/dev/block/mmcblk0", "dd of=/dev/block/bootdevice/by-name/persist", "mkfs.ext4 /dev/block/mmcblk0p5", "x" * 5000, "cat x > /dev/block/platform/a/by-name/modemst1",
                    "echo 1 > /dev/block/mmcblk0boot0", "rm -r /efs", "rm /persist/x", "sgdisk -Z /dev/sda", "fastboot flash aboot x", "fastboot oem unlock"):
            self.assertIn("error", redev.answer({"op": "propose", "id": i, "cmd": bad, "why": ""}), bad[:40])
        for good in ("setprop persist.sys.x 1", "TZ=UTC date", "rpm -qa", "dd if=/sdcard/boot.img of=/dev/block/mmcblk0p35", "cat /sys/kernel/param"):
            self.assertIsNone(redev.FORBIDDEN.search(good), good)
        n = redev.answer({"op": "propose", "id": i, "cmd": "touch /data/x", "why": "prova"})["n"]
        self.assertIn("error", redev.answer({"op": "propose", "id": i, "cmd": "id", "why": ""}))	# one at a time
        self.assertEqual(self.one()["pending"]["cmd"], "touch /data/x")
        self.assertFalse(os.path.exists(TMP + "/calls"))	# nothing ran yet
        self.assertIn("error", redev.answer({"op": "decide", "id": i, "n": n + 1, "ok": True}))
        n = redev.answer({"op": "propose", "id": i, "cmd": "touch /data/x", "why": "prova"})["n"]
        self.assertEqual(redev.answer({"op": "decide", "id": i, "n": n, "ok": True}), {"result": "eseguo"})
        self.assertIn("error", redev.answer({"op": "decide", "id": i, "n": n, "ok": True}))	# one yes, one run
        for _ in range(100):
            w = redev.answer({"op": "device", "id": i})["writes"]
            if w:
                break
            time.sleep(0.02)
        self.assertEqual((w[0]["ok"], w[0]["code"], w[0]["out"].strip()), (True, 0, "fatto <omesso>"))
        with open(TMP + "/calls") as f:
            self.assertEqual(f.read().strip(), "-s usb:1-4 shell touch /data/x")
        n = redev.answer({"op": "propose", "id": i, "cmd": "rm x", "why": ""})["n"]
        redev.answer({"op": "decide", "id": i, "n": n, "ok": "sì"})	# only a real true is a yes
        time.sleep(0.1)
        self.assertFalse(redev.answer({"op": "device", "id": i})["writes"][0]["ok"])

    def test_drivers(self):
        import readings
        d = {x["key"]: x["state"] for x in readings.drivers({
            "bus": "platform a name= driver=msm_dsi\ni2c 1-20 name=rmi4 driver=rmi4_i2c\ni2c 9-36 name=max17042 driver=\npci 0:1 name= driver=ath10k_pci\nplatform c name= driver=camss\nplatform m name= driver=sdhci_msm\niio iio:device0 name=accel driver=",
            "schermo": "card0-DSI-1 connected 1080x1920", "interfacce": "3: wlan0: <UP> state UP", "fotocamere": "", "ingressi": 'N: Name="gpio-keys"',
            "frequenze": "x/cpu/online: 0-3\nx/cpu/possible: 0-7"})}
        self.assertEqual({k: d[k] for k in ("schermo", "tocco", "wifi", "tasti", "batteria", "fotocamere", "nfc", "processore", "bluetooth", "sensori")},
                         {"schermo": "attivo", "tocco": "attivo", "wifi": "attivo", "tasti": "attivo", "batteria": "manca", "fotocamere": "parziale", "nfc": "manca", "processore": "parziale", "bluetooth": "manca", "sensori": "manca"})
        self.assertEqual(readings.drivers({"bus": ""}), [])

    def test_boot_from_ram(self):
        put(TMP + "/data/builds/x/a", "")
        plug("1-4", 8, "18d1:d00d", "ff/42/03")
        redev.tick()
        i = self.one()["id"]
        put(TMP + "/data/builds/%s/ok.img" % i, "ANDROID!" + "\0" * 56 + "quiet" + "\0" * 600)
        put(TMP + "/data/builds/%s/no.img" % i, "x")
        b = {x["name"]: x for x in redev.answer({"op": "device", "id": i})["builds"]}
        self.assertEqual((b["ok.img"]["cmdline"], b["no.img"]["valid"]), ("quiet", False))
        for bad in ("no.img", "../../x", ""):
            self.assertIn("error", redev.answer({"op": "boot", "id": i, "name": bad}))
        self.assertIn("result", redev.answer({"op": "boot", "id": i, "name": "ok.img"}))
        self.wait(i)
        for _ in range(100):
            if redev.answer({"op": "device", "id": i})["writes"]:
                break
            time.sleep(0.02)
        with open(TMP + "/calls") as f:
            self.assertRegex(f.read(), r"-s usb:1-4 boot \S+/ok\.img")

    def test_reboot_and_boot_chain(self):
        plug("1-4", 8, "18d1:4ee7", "ff/42/01")
        put(TMP + "/bin/adb", "#!/bin/sh\ncase \"$*\" in devices*) echo List; echo '%s device usb:1-4 x';; *) echo \"adb $@\" >> %s/calls;; esac\n" % (SERIAL, TMP), 0o755)
        redev.tick()
        i = self.one()["id"]
        self.assertEqual(self.one()["targets"], ["sistema", "fastboot", "recovery"])
        self.assertIn("error", redev.answer({"op": "reboot", "id": i, "name": "download"}))
        self.assertIn("error", redev.answer({"op": "reboot", "id": i, "name": "; id"}))
        put(TMP + "/data/builds/%s/ok.img" % i, "ANDROID!" + "\0" * 700)
        self.assertIn("result", redev.answer({"op": "boot", "id": i, "name": "ok.img"}))
        self.assertIn("error", redev.answer({"op": "reboot", "id": i, "name": "sistema"}))	# one thing at a time
        unplug("1-4")
        redev.tick()
        plug("1-4", 9, "18d1:d00d", "ff/42/03")
        redev.tick()
        for _ in range(150):
            w = redev.answer({"op": "device", "id": i})["writes"]
            if w:
                break
            time.sleep(0.02)
        self.assertEqual(w[0]["code"], 0)
        with open(TMP + "/calls") as f:
            calls = f.read().splitlines()
        self.assertEqual(calls[0], "adb -s usb:1-4 reboot bootloader")
        self.assertRegex(calls[1], r"-s usb:1-4 boot \S+/ok\.img")

    def test_every_mode(self):
        for usb, iface, state in (("04e8:685d", "02/02/01", "download"), ("04e8:685e", "ff/42/01", "adb"), ("04e8:6860", "06/01/01", "senza-adb"),
                                  ("0e8d:2000", "02/02/01", "bootrom"), ("2207:330c", "ff/06/05", "bootrom"), ("18d1:d002", "02/0d/00", "gadget"),
                                  ("18d1:d00d", "ff/42/03", "fastboot"), ("1234:5678", "ff/00/00", "altro")):
            self.assertEqual(redev.usb_state(usb, [iface]), state, usb)

    def test_mask(self):
        t = redev.mask("[ro.serialno]: [zz]\nimei 123456789012345\nmac 00:11:22:aa:bb:cc androidboot.serialno=zz x", {"serial": SERIAL})
        self.assertEqual(t, "[ro.serialno]: <omesso>\nimei <imei>\nmac <mac> androidboot.serialno=<omesso> x")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
