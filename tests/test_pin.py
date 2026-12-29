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

    def ask(self, method, path, pin=None, src="127.0.0.2"):	# 127.0.0.2 = "another device"
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10, source_address=(src, 0))
        c.request(method, path, body="{}" if method == "POST" else None, headers={"X-Pin": pin} if pin else {})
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
