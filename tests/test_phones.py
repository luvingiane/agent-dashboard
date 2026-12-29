#!/usr/bin/env python3
"""phones.py: names to look up, tasks out of a model's answer, a whole generation with a fake model.

  python3 tests/test_phones.py
"""
import json
import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import phones  # noqa: E402

TASK = {"component": "Wi-Fi", "title": "Accendere il Wi-Fi", "why": "bcm4330 su mmc", "steps": ["Leggi il driver"], "deliverable": "patch", "test": "ip link"}


class Phones(unittest.TestCase):
    def test_queries(self):
        self.assertEqual(phones.queries({"brand": "samsung", "model": "GT-I9100", "product": "Gadget Serial"}), ["samsung GT-I9100"])
        self.assertEqual(phones.queries({"brand": "OnePlus", "product": "OnePlus 2 op2boot"}), ["OnePlus 2"])
        self.assertEqual(phones.queries({"product": "Android", "facts": {"Identità": {"Scheda": "OnePlus 2 (A2003)"}}}), ["OnePlus 2"])

    def test_own_photo(self):
        d = tempfile.mkdtemp()
        self.assertEqual(phones.own_photo("d1", d), "")
        self.assertTrue(phones.own_photo("../d1", d, b"x").startswith("foto-d1.jpeg?"))
        self.assertEqual(os.listdir(d), ["foto-d1.jpeg"])
        self.assertEqual(phones.own_photo("d1", d, b""), "")

    def test_parse(self):
        call = {"tool_calls": [{"function": {"name": "submit_tasks", "arguments": json.dumps({"tasks": [TASK, {"title": "vuoto"}, 3]})}}]}
        self.assertEqual(phones.parse_tasks(call), [TASK])
        self.assertEqual(phones.parse_tasks({"content": "Ecco:\n```json\n" + json.dumps({"tasks": [TASK]}) + "\n```"}), [TASK])
        for bad in ({}, {"content": "non posso"}, {"content": '{"tasks": "x"}'}, {"content": "[1]"}):
            self.assertEqual(phones.parse_tasks(bad), [])

    def test_generate(self):
        asked, made = [], []

        def call(key, model, messages, tools):
            asked.append(messages[0]["content"])
            return {"choices": [{"message": {"content": json.dumps({"tasks": [TASK] * 5}) if len(asked) > 1 else "boh"}}]}
        sys.modules["agent"] = types.SimpleNamespace(call=call, api_key=lambda: "k")
        phones.sources = lambda code, say: {"Linux mainline": tempfile.gettempdir()}
        phones.generate({"id": "d1", "model": "GT-I9100", "facts": {}}, {"bus": "sdio mmc1 name= driver=", "imei": "segreto"}, ["già fatto"], "", 3, "/dati",
                        lambda title, body: made.append((title, body)) or len(made))
        g = phones.gen["d1"]
        self.assertEqual((g["state"], g["tasks"], len(asked)), ("fatto", [1, 2, 3], 2))	# second try, no more than asked
        self.assertIn("sdio mmc1", asked[0])
        self.assertIn("già fatto", asked[0])
        self.assertNotIn("segreto", asked[0])
        self.assertIn("1. Leggi il driver", made[0][1])
        self.assertIn("`/dati/reports/gt-i9100-wi-fi-", made[0][1])


if __name__ == "__main__":
    unittest.main()
