#!/usr/bin/env python3
"""The project list reads the tasks once, however many repos there are.

  python3 tests/test_projects.py
"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
TMP = tempfile.TemporaryDirectory()
os.environ.update(AGENT_DATA=os.path.join(TMP.name, "data"), AGENT_WORKDIR=TMP.name)
for d in ("tasks", "logs", "review"):
    os.makedirs(os.path.join(TMP.name, "data", d))
import dashboard  # noqa: E402


class Projects(unittest.TestCase):
    def test_tasks_read_once(self):
        root = os.path.join(TMP.name, "repos")
        for n in "abc":
            subprocess.run(["git", "init", "-q", os.path.join(root, n)], check=True)
        dashboard.write_json(dashboard.TASK_PROJECTS, {"7": "b"})
        s = dict(dashboard.settings(), project_roots=[root], pinned_projects=[])
        with mock.patch.object(dashboard, "settings", return_value=s), \
             mock.patch.object(dashboard, "all_jobs", return_value=[{"num": 7}]) as jobs:
            got = {p["name"]: p["tasks"] for p in dashboard.project_list()}
        self.assertEqual({k: got[k] for k in "abc"}, {"a": [], "b": [{"num": 7}], "c": []})
        self.assertEqual(jobs.call_count, 1)


if __name__ == "__main__":
    unittest.main()
