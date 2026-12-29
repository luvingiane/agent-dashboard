#!/usr/bin/env python3
"""The PIN: asked to other devices for reads and changes, never seen by agents.

  python3 tests/test_pin.py
"""
import http.client
import os
import shutil
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp()
os.environ.update(AGENT_DATA=os.path.join(TMP, "data"), AGENT_WORKDIR=TMP, AGENT_DASH_PIN="finto-123")
for d in ("tasks", "logs", "review"):
    os.makedirs(os.path.join(TMP, "data", d))
import dashboard  # noqa: E402
CHILD_ENV_HAS_PIN = "AGENT_DASH_PIN" in os.environ	# after the import, as for the processes it starts
import agent  # noqa: E402


class Pin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = dashboard.ThreadingHTTPServer(("0.0.0.0", 0), dashboard.H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(TMP)

    def ask(self, method, path, pin=None, src="127.0.0.2", body="{}"):	# 127.0.0.2 = "another device"
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10, source_address=(src, 0))
        c.request(method, path, body=body if method == "POST" else None, headers={"X-Pin": pin} if pin else {})
        code = c.getresponse().status
        c.close()
        return code

    def test_remote_needs_pin(self):
        for path in ("/api/jobs", "/api/settings", "/api/job/1/logs", "/api/projects"):
            self.assertEqual(self.ask("GET", path), 403, path)
            self.assertEqual(self.ask("GET", path, "sbagliato"), 403, path)
        self.assertEqual(self.ask("POST", "/api/new"), 403)
        self.assertEqual(self.ask("GET", "/api/jobs", "finto-123"), 200)
        self.assertEqual(self.ask("POST", "/api/new", "finto-123"), 400)	# past the PIN: title missing

    def test_page_files(self):
        for path in ("/static/app/main.js", "/static/app/app.css"):
            self.assertEqual(self.ask("GET", path), 200)
        for path in ("/static/app/../../dashboard.py", "/static/dashboard.py", "/static/app/x.js"):
            self.assertEqual(self.ask("GET", path), 404, path)

    def test_devices_through_redev(self):
        import json
        import socket
        path = os.path.join(TMP, "sock")
        self.assertIn("error", dashboard.redev(op="list"))	# no service: a message, not a crash
        s = socket.socket(socket.AF_UNIX)
        s.bind(path)
        s.listen()
        got = []

        def serve():
            for _ in range(2):
                c = s.accept()[0]
                got.append(json.loads(c.recv(9999)))
                c.sendall(json.dumps({"devices": []} if got[-1]["op"] == "list" else {"error": "no"}).encode())
                c.close()
        threading.Thread(target=serve, daemon=True).start()
        dashboard.REDEV_SOCK = path
        self.assertEqual(self.ask("GET", "/api/devices"), 403)
        self.assertEqual(self.ask("GET", "/api/devices", "finto-123"), 200)
        self.assertEqual(self.ask("POST", "/api/device/recon", "finto-123"), 409)
        self.assertEqual([g["op"] for g in got], ["list", "recon"])
        s.close()

    def test_task_gets_the_phone_readings(self):
        old, dashboard.redev = dashboard.redev, lambda **q: {"text": "i2c 3-4a"} if q["op"] == "file" else {
            "device": {"id": "d1", "name": "Galaxy", "codename": "GT-I9100", "facts": {}}, "runs": [{"run": "1", "files": [{"name": "bus", "label": "Bus", "ok": True}, {"name": "no", "label": "", "ok": False}, {"name": "imei", "label": "Codici IMEI", "ok": True}]}]}
        src, dashboard.phones.sources = dashboard.phones.sources, lambda code, say: {}
        q, dashboard.start_queue = dashboard.start_queue, lambda: "finta"
        try:
            num = dashboard.new_task("Tocco", "Fai", device="d1")[0]
        finally:
            dashboard.redev, dashboard.start_queue, dashboard.phones.sources = old, q, src
        self.assertEqual(dashboard.phones.folder("oneplus2"), "oneplus2")
        text = open(next(p for n, _, p in dashboard.task_files() if n == num)).read()
        self.assertIn("/phones/d1/`: bus.txt (Bus)", text)
        self.assertIn("/telefoni/i9100`", text)
        self.assertNotIn("imei", text.lower())
        self.assertFalse(os.path.exists(os.path.join(dashboard.G, "phones", "d1", "imei.txt")))
        self.assertEqual(open(os.path.join(dashboard.G, "phones", "d1", "bus.txt")).read(), "i2c 3-4a")

    def test_who_may_change_a_phone(self):
        import http.client
        import assistant
        dashboard.redev = lambda **q: {"n": 1}

        def code(path, src, **h):
            c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10, source_address=(src, 0))
            c.request("POST", "/api/device/" + path, body="{}", headers=h)
            return c.getresponse().status
        me = {"X-Pin": "finto-123"}
        self.assertEqual(code("propose", "127.0.0.1"), 403)	# any local process
        self.assertEqual(code("propose", "127.0.0.1", **{"X-Claude": assistant.TOKEN}), 200)
        self.assertEqual(code("propose", "127.0.0.2", **me), 200)
        self.assertEqual(code("decide", "127.0.0.1", **{"X-Claude": assistant.TOKEN}), 403)	# Claude cannot say yes to itself
        self.assertEqual(code("decide", "127.0.0.2", **me), 403)	# nor from the owner's computer, with the PIN alone
        self.assertEqual(code("decide", "127.0.0.2", **me, **{"X-Page": "1"}), 200)

    def test_settings_are_saved(self):
        for src, allowed in (("127.0.0.2", False), ("127.0.0.1", True)):	# this switch only from the server itself
            self.assertEqual(self.ask("POST", "/api/settings", "finto-123", src, '{"title":"Prova","claude_send_enabled":true}'), 200)
            s = dashboard.settings()
            self.assertEqual((s["title"], bool(s.get("claude_send_enabled"))), ("Prova", allowed))

    def test_page_and_local_open(self):
        self.assertEqual(self.ask("GET", "/"), 200)	# the page itself asks for the PIN
        self.assertEqual(self.ask("GET", "/api/jobs", src="127.0.0.1"), 200)

    def test_agents_do_not_see_it(self):
        self.assertFalse(CHILD_ENV_HAS_PIN)
        os.environ["AGENT_DASH_PIN"] = "finto-123"
        try:
            out = agent.tool_run("env; echo fine")
        finally:
            del os.environ["AGENT_DASH_PIN"]
        self.assertIn("fine", out)
        self.assertNotIn("finto-123", out)


if __name__ == "__main__":
    unittest.main()
