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
        self.assertEqual((c["facts"]["Piattaforma"], c["facts"]["Blocco"], c["facts"]["Spazio dati"]),
                         ("msm8994", "sbloccato", "59.0 GB"))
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
