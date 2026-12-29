#!/usr/bin/env python3
"""The Assistant (with a fake claude) and the MCP server (with a fake dashboard).

  python3 tests/test_assistant.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

TMP = tempfile.mkdtemp()
os.environ.update(CLAUDE_CONFIG_DIR=TMP + "/home", AGENT_WORKDIR=TMP, AGENT_DASH_PIN="finto-123", PATH=TMP + "/bin:" + os.environ["PATH"])
os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import assistant  # noqa: E402
import mcp_server  # noqa: E402

FAKE = """#!/usr/bin/env python3
import json, os, sys
said = sys.stdin.read()
json.dump({"argv": sys.argv[1:], "pin": "AGENT_DASH_PIN" in os.environ, "said": said}, open(%r, "w"))
if "rotto" in said: sys.exit("boom")
for e in ({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Guardo."}}},
          {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__dashboard__list_tasks", "input": {"query": "wifi"}}]}},
          {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Tre comp"}}},
          {"type": "result", "result": "Tre compiti."}): print(json.dumps(e), flush=True)
""" % (TMP + "/seen")


class Assistant(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.makedirs(TMP + "/bin")
        os.makedirs(TMP + "/home")
        with open(TMP + "/bin/claude", "w") as f:
            f.write(FAKE)
        os.chmod(TMP + "/bin/claude", 0o755)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP)

    def say(self, text, chat=""):
        r = assistant.send(chat, text)
        for _ in range(200):
            if r["chat"] not in assistant.live:
                break
            time.sleep(0.02)
        with open(TMP + "/seen") as f:
            return r["chat"], assistant.read_chat(r["chat"])["messages"], json.load(f)

    def test_chat(self):
        self.assertIn("error", assistant.send("", "ciao"))	# not logged in
        with open(TMP + "/home/.credentials.json", "w") as f:
            f.write('{"claudeAiOauth": {"x": 1}}')
        self.assertIn("error", assistant.send("", "  "))
        self.assertRaises(ValueError, assistant.send, "../../x", "ciao")
        chat, ms, seen = self.say("quanti compiti?")
        self.assertEqual([(m["role"], m["text"]) for m in ms], [("user", "quanti compiti?"), ("assistant", "Tre compiti.")])
        self.assertEqual([(s["tool"], s["before"]) for s in ms[1]["steps"]], [("mcp__dashboard__list_tasks", "Guardo.")])
        self.assertFalse(seen["pin"])
        self.assertIn("--session-id", seen["argv"])
        self.assertIn("Bash", seen["argv"][seen["argv"].index("--disallowedTools") + 1].split(","))
        _, ms, seen = self.say("e poi?", chat)
        self.assertEqual(seen["argv"][seen["argv"].index("--resume") + 1], chat)
        self.assertEqual(assistant.status()["chats"][0]["title"], "quanti compiti?")
        chat, ms, _ = self.say("rotto")
        self.assertIn("boom", ms[-1]["error"])
        _, ms, seen = self.say("riprova", chat)	# nothing to resume: a new session that knows what was said
        self.assertIn("--session-id", seen["argv"])
        self.assertIn("Proprietario: rotto", seen["said"])
        self.assertEqual(ms[2]["text"], "riprova")

    def test_options(self):
        c = assistant.command("x", True, model="opus", effort="high", plan=True, pony="ultra")
        self.assertEqual((c[c.index("--effort") + 1], c[c.index("--permission-mode") + 1]), ("high", "plan"))
        self.assertIn("mcp__dashboard__create_task", c[c.index("--disallowedTools") + 1])	# a plan starts nothing
        self.assertIn("livello ultra", c[-1])
        self.assertNotIn("mcp__dashboard__create_task", " ".join(assistant.command("x", True)))
        with open(TMP + "/home/.credentials.json", "w") as f:
            f.write('{"claudeAiOauth": {"x": 1}}')
        self.assertIn("error", assistant.send("", "ciao", effort="--danger"))
        os.makedirs(TMP + "/home/skills/prova")
        with open(TMP + "/home/skills/prova/SKILL.md", "w") as f:
            f.write("---\nname: prova\ndescription: Una prova.\n---\n")
        self.assertIn({"name": "prova", "text": "Una prova.", "kind": "skill"}, assistant.commands()["commands"])

    def test_mcp(self):
        calls = []

        def api(path, body=None, timeout=60):
            calls.append((path, body))
            if path == "devices":
                return {"devices": [{"id": "d1", "name": "Galaxy", "present": True, "label": "Android", "read": 1}, {"id": "d2", "name": "OnePlus", "present": False, "read": None}]}
            if path == "jobs":
                return {"queue": True, "running": 0, "queued": 0, "jobs": [{"num": 7, "title": "Wi-Fi", "state": "fatto", "verdict": "", "last_model": "", "exec": "auto", "steps": 3, "device": "d1"}]}
            return {"num": 8, "result": "coda già attiva"}
        mcp_server.api = api
        ask = lambda m, **p: mcp_server.answer({"id": 1, "method": m, "params": p})	# noqa: E731
        self.assertEqual(ask("initialize", protocolVersion="2025-06-18")["protocolVersion"], "2025-06-18")
        tools = {t["name"]: t for t in ask("tools/list")["tools"]}
        self.assertFalse(tools["create_task"]["annotations"]["readOnlyHint"])
        call = lambda n, **a: ask("tools/call", name=n, arguments=a)	# noqa: E731
        self.assertIn("7 | fatto", call("list_tasks", phone="galaxy")["content"][0]["text"])
        self.assertFalse(call("create_task", title="T", instructions="I", phone="galaxy", priority="alta")["isError"])
        self.assertEqual(calls[-1], ("new", {"title": "T", "body": "I", "device": "d1", "prio": 2, "exec": "auto"}))
        for bad in (call("create_task", title="solo titolo"), call("list_tasks", phone="nokia"), call("boh"), call("read_task", num="x")):
            self.assertTrue(bad["isError"])
        self.assertIsNone(ask("boh"))


if __name__ == "__main__":
    unittest.main()
