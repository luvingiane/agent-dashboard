#!/usr/bin/env python3
"""Cooldown, gateway pause and API->CLI handoff, against a fake gateway.

  python3 tests/test_cooldown.py

The fake gateway answers /models with three tool-capable models and
/chat/completions with whatever MODE says for the requested model.
"""
import http.server
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODELS = ["m-a", "m-b", "m-c"]
MODE = {}	# model id (or "*") -> (status, body)


class Gateway(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200, {"data": [{"id": m, "execution_status": "ready", "available": True,
                                   "supported_parameters": ["tools"]} for m in MODELS]})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        mid = req["model"]
        code, body = MODE.get(mid) or MODE.get("*") or (200, None)
        if code == 200:
            body = {"model": mid, "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"total_tokens": 10}}
        self.reply(code, body)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.data = tempfile.mkdtemp(prefix="agent-test-")
        os.makedirs(os.path.join(self.data, "logs"))
        os.environ.update(AGENT_DATA=self.data, AGENT_TPM_LIMIT="0", AGENT_API_KEY="test",
                          AGENT_API_URL="http://127.0.0.1:%d/v1/chat/completions" % self.srv.server_port)
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        sys.modules.pop("agent", None)
        self.agent = importlib.import_module("agent")
        self.agent.time.sleep = lambda s: None	# the waits are not what is tested
        MODE.clear()

    def tearDown(self):
        self.agent.time.sleep = time.sleep
        shutil.rmtree(self.data, ignore_errors=True)

    def learned(self):
        return self.agent._json_load(self.agent.LEARNED_FILE, {})

    def call(self, model="auto", **kw):
        return self.agent.call("test", model, [{"role": "user", "content": "hi"}], [], **kw)


class Cooldown(Base):
    def test_gateway_down_does_not_rest_the_models(self):
        MODE["*"] = (502, b"502 Bad Gateway")
        with self.assertRaises(self.agent.ApiCooldownFallback):
            self.call(cooldown_limit=8, max_wait=120)
        now = time.time()
        self.assertTrue(os.path.exists(self.agent.GATEWAY_FILE))
        for mid, v in self.learned().items():
            self.assertLessEqual(v.get("until", 0) - now, 61, mid)	# was 900 s per model

    def test_gateway_pause_clears_on_success(self):
        MODE["m-a"] = (502, b"bad gateway")
        d = self.call()
        self.assertEqual(d["_picked"], "m-b")
        self.assertFalse(os.path.exists(self.agent.GATEWAY_FILE))

    def test_bad_request_skips_the_model_for_this_task_only(self):
        MODE["m-a"] = (400, {"error": {"message": "context too long"}})
        d = self.call()
        self.assertEqual(d["_picked"], "m-b")
        self.assertNotIn("m-a", self.learned())
        self.assertIn("m-a", self.agent.SKIP)

    def test_quota_429_rests_until_the_next_probe(self):
        reset = time.time() + 4 * 3600
        MODE["m-a"] = (429, {"error": {"code": "routing_exhausted", "retryAtMs": int(reset * 1000)}})
        d = self.call()
        self.assertEqual(d["_picked"], "m-b")
        v = self.learned()["m-a"]
        self.assertAlmostEqual(v["until"], time.time() + self.agent.PROBE_EVERY, delta=5)
        self.assertAlmostEqual(v["reset"], reset, delta=5)
        self.assertNotIn("tpm", v)

    def test_all_models_out_for_hours_hands_off_at_once(self):
        MODE["*"] = (429, {"error": {"code": "routing_exhausted",
                                     "retryAtMs": int((time.time() + 4 * 3600) * 1000)}})
        with self.assertRaises(self.agent.ApiCooldownFallback):
            self.call(cooldown_limit=8, max_wait=120)
        self.assertEqual(self.agent.CD_WAITS["n"], 1)	# no counting to 8 first

    def test_many_resting_models_do_not_end_the_task(self):
        # 20 models answer 429, the 21st works: the old budget of 12 errors
        # ended the task ("troppi errori") before reaching it
        extra = ["a-%02d" % i for i in range(20)]
        MODELS[:0] = extra
        try:
            for m in extra:
                MODE[m] = (429, {"error": {"code": "rate_limit_exceeded"}})
            self.assertEqual(self.call()["_picked"], "m-a")
        finally:
            del MODELS[:len(extra)]


class Reserve(Base):
    def lim(self, **models):
        return {"default": {"tpm": 7000, "rpm": 1}, "prefer": [], "avoid_prefix": [], "models": models}

    def test_reasons(self):
        a = self.agent
        self.assertEqual(a._reserve(100, ["m-a"], self.lim())[0], "m-a")
        self.assertEqual(a._reserve(100, ["m-a"], self.lim())[2], "busy")	# rpm 1: free in a minute
        soon = {"until": time.time() + 500}
        self.assertEqual(a._reserve(100, ["m-b"], self.lim(**{"m-b": soon}))[2], "cooldown")
        # one resting and one only busy: not a cooldown of the pool
        self.assertEqual(a._reserve(100, ["m-b", "m-a"], self.lim(**{"m-b": soon}))[2], "busy")
        a.gateway_fail()
        self.assertEqual(a._reserve(100, ["m-c"], self.lim())[2], "gateway")

    def test_one_agent_does_not_starve_the_others(self):
        a = self.agent
        lim = {**self.lim(), "default": {"tpm": 40000, "rpm": 10}}
        # eight agents asking at once with a normal request (12k tokens): nobody waits
        got = [a._reserve(12000, ["m-a", "m-b", "m-c"], lim)[0] for _ in range(8)]
        self.assertEqual(got, ["m-a"] * 3 + ["m-b"] * 3 + ["m-c"] * 2)
        # what was booked and not used comes back, and is still one request
        a._settle(12000, 2000, "m-a")
        self.assertEqual(a._reserve(12000, ["m-a"], lim)[0], "m-a")
        with open(a.TPM_LEDGER) as f:
            self.assertEqual(sum(l.split()[2] == "m-a" for l in f), 4)

    def test_compact_keeps_what_was_not_read_yet(self):
        long = "x" * 1000
        msgs = [{"role": "system", "content": ""}, {"role": "user", "content": ""}, {"role": "assistant", "content": ""}]
        msgs += [{"role": "tool", "content": long}] * 1 + [{"role": "assistant", "content": ""}] + [{"role": "tool", "content": long} for _ in range(8)]
        msgs = [dict(m) for m in msgs]
        self.agent.compact(msgs)
        self.assertEqual([len(m["content"]) for m in msgs[5:]], [1000] * 8)	# eight reads asked at once
        self.assertLess(len(msgs[3]["content"]), 300)	# an older one, already read

    def test_order_of_models(self):
        lim = {"prefer": ["b", "a"], "then": ["z"], "avoid_prefix": ["tiny-"]}
        self.assertEqual(self.agent.candidates(lim, {"a", "b", "c", "tiny-1", "z"}), ["b", "a", "z", "c"])
        self.assertEqual(self.agent.candidates(lim, set()), ["auto"])
        self.assertEqual(self.agent.candidates({"prefer": [], "avoid_prefix": []}, {"x"}), ["x"])

    def test_busy_waits_do_not_hand_off(self):
        a = self.agent
        a._reserve(100, ["m-a"], self.lim())
        a.limits = lambda: self.lim()
        # m-a is at its per-minute limit; the wait must not raise the handoff.
        # sleep() "passes" the minute by dropping the ledger.
        a.time.sleep = lambda s: os.remove(a.TPM_LEDGER)
        self.assertEqual(self.call("m-a", cooldown_limit=1, max_wait=1)["_picked"], "m-a")

    def test_review_uses_every_better_model(self):
        a = self.agent
        a.limits = lambda: {**self.lim(), "prefer": ["m-a", "m-b", "m-c"]}
        self.assertEqual(a.pick_reviewers("m-c", "test"), ["m-a", "m-b"])
        self.assertEqual(a.pick_reviewers("m-a", "test"), [])	# the best one: Claude
        # rpm 1: the second call goes to the next reviewer instead of waiting
        picked = [self.call(["m-a", "m-b"])["_picked"] for _ in range(2)]
        self.assertEqual(picked, ["m-a", "m-b"])

    def test_learned_tpm_expires(self):
        a = self.agent
        a.learn("m-a", tpm=4000, tpm_at=time.time())
        a.learn("m-b", tpm=4000, tpm_at=time.time() - a.TPM_LEARN_TTL - 10)
        a.learn("m-c", tpm=4000)	# written by an older runner: no date
        lim = a.limits()
        self.assertEqual(a.model_limit(lim, "m-a")["tpm"], 4000)
        self.assertEqual(a.model_limit(lim, "m-b")["tpm"], lim["default"]["tpm"])
        self.assertEqual(a.model_limit(lim, "m-c")["tpm"], lim["default"]["tpm"])


class Handoff(Base):
    def test_client_that_refused_is_skipped(self):
        a = self.agent
        def j(name, v):
            with open(os.path.join(self.data, name), "w") as f:
                json.dump(v, f)
        j("settings.json", {"remote_hosts": ["pc1", "pc2"], "cli_fallback_workdir": self.data,
                            "api_fallback": {"order": ["cli:nonesiste"]}})
        j("task-models.json", {"7": "cli:nonesiste@pc1"})
        open(os.path.join(self.data, "logs", "07-x.remote-paused"), "w").close()
        self.assertEqual(a.hosts_down(), {"pc1"})
        self.assertEqual(a.handoff_to_cli(9, "09-y", "auto", None), "cli:nonesiste@pc2")
        # every client down: the task stays on the API and gets no workdir
        open(os.path.join(self.data, "logs", "09-y.remote-paused"), "w").close()
        self.assertIsNone(a.handoff_to_cli(10, "10-z", "auto", None))
        self.assertNotIn("10", a._json_load(os.path.join(self.data, "task-workdirs.json"), {}))
        # an old pause does not count
        for f in ("07-x", "09-y"):
            os.utime(os.path.join(self.data, "logs", f + ".remote-paused"), (1, 1))
        self.assertEqual(a.hosts_down(), set())


STUB = '''#!/usr/bin/env python3
import os, re, sys
g = os.environ["AGENT_DATA"]; name = os.path.basename(sys.argv[1])[:-3]
mark = os.path.join(g, "ran-once")
if not os.path.exists(mark):
    open(mark, "w").close()
    print("[%s] fallback API->CLI dopo 1 attese di cooldown: compito assegnato a cli:x (rc=3, la coda lo rilancia li)" % name, file=sys.stderr)
    sys.exit(3)
open(os.path.join(g, "STATO.md"), "a").write("\\nFATTO %s\\n" % int(re.match(r"\\d+", name).group(0)))
'''


class Queue(unittest.TestCase):
    def test_task_handed_to_a_cli_starts_again_in_the_same_run(self):
        tmp = tempfile.mkdtemp(prefix="queue-test-")
        try:
            app, data = os.path.join(tmp, "app"), os.path.join(tmp, "data")
            os.makedirs(app)
            os.makedirs(os.path.join(data, "tasks"))
            for f in ("queue.sh", "pending.py", "watchdog.py"):
                shutil.copy(os.path.join(HERE, f), app)
            with open(os.path.join(app, "agent.py"), "w") as f:
                f.write(STUB)
            with open(os.path.join(data, "tasks", "01-prova.md"), "w") as f:
                f.write("# prova\n")
            r = subprocess.run(["bash", os.path.join(app, "queue.sh"), "1"], cwd=tmp, timeout=120,
                               capture_output=True, text=True,
                               env={**os.environ, "AGENT_DATA": data, "QUEUE_POLL": "1"})
            out = r.stdout + r.stderr
            self.assertEqual(out.count("start 01-prova"), 2, out)
            self.assertIn("rilancio 01-prova sulla CLI", out)
            with open(os.path.join(data, "STATO.md")) as f:
                self.assertIn("FATTO 1", f.read())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
