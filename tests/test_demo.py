"""The guided demo (scripts/demo.py) must keep telling its whole story.

It starts a real server and witness on free ports with a throw-away database,
acts out ingest -> sealing -> two-person unlock -> audit, and exits non-zero if
any step does not behave as claimed (including: both tampering attacks must be
caught). That makes the README's two-minute demo a tested thing, not a promise.
"""
import os
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestGuidedDemo(unittest.TestCase):
    def test_the_whole_story_runs_and_both_attacks_are_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, NO_COLOR="1", PYTHONUNBUFFERED="1")
            for k in [k for k in env if k.startswith("JUSTIKEY_")]:
                del env[k]
            p = subprocess.run(
                [sys.executable, os.path.join(ROOT, "scripts", "demo.py"), "--no-serve",
                 "--data-dir", os.path.join(tmp, "demo"),
                 "--port", str(free_port()), "--witness-port", str(free_port())],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
            out = p.stdout + p.stderr
            self.assertEqual(p.returncode, 0, out)
            for needle in ("0 of 14 sample plates appear", "4 records disclosed",
                           "discarded as low-certainty",
                           "sealed plate-region crop",
                           "not a finding of guilt",
                           "DENIED and logged", "the hash chain breaks",
                           "prove entries were removed", "Story complete",
                           "laptop demo (local mode)",
                           "split only holds with a"):
                self.assertIn(needle, out)


if __name__ == "__main__":
    unittest.main()
