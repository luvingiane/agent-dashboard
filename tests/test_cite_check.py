#!/usr/bin/env python3
"""cite-check.py: citazioni giuste, oltre la fine, inesistenti, in una sottocartella.

  python3 tests/test_cite_check.py
"""
import os
import subprocess
import sys
import tempfile
import unittest

TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cite-check.py")


class CiteCheck(unittest.TestCase):
    def test_citations(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "linux", "drivers"))
            with open(os.path.join(d, "linux", "drivers", "a.c"), "w") as f:
                f.write("1\n2\n3\n")
            rep = os.path.join(d, "r.md")
            with open(rep, "w") as f:
                f.write("a.c:3 drivers/a.c:2 a.c:9 manca.c:1\n")

            def run(*roots):
                r = subprocess.run([sys.executable, TOOL, d, rep, *roots], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                return r.stdout.splitlines()

            wrong = ["citazione oltre la fine del file: a.c:9", "citazione a file inesistente: manca.c:1"]
            self.assertEqual(run("linux"), wrong)
            self.assertEqual(run(), ["citazione a file inesistente: drivers/a.c:2"] + wrong)
        bad = subprocess.run([sys.executable, TOOL, "/", "/manca.md"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
