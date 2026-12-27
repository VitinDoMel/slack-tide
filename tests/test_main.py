"""The sandbox entry point, run as the grader runs it: a separate process and two folders."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def grade(source: Path, target: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, MAKEFUN_BOT_DIR=str(source), MAKEFUN_OUTPUT_DIR=str(target))
    return subprocess.run([sys.executable, str(ROOT / "main.py")], env=env, capture_output=True, text=True)


class Entry(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def test_two_runs_give_the_repository_file_byte_for_byte(self):
        want = (ROOT / "PREDICTED.json").read_bytes()
        for name in ("one", "two"):
            done = grade(ROOT, self.tmp / name)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((self.tmp / name / "PREDICTED.json").read_bytes(), want)

    def test_a_file_that_is_no_bind_is_refused(self):
        good = {"handle": "h", "order": {"id": "o"}, "receipt": {"signature": "s"}}
        bad = [b"{", b"[]", b"\xff"] + [json.dumps(d).encode() for d in (
            {**good, "handle": ""}, {**good, "order": None}, {**good, "receipt": {}}, {**good, "pad": "x" * 17000})]
        for raw in bad:
            with self.subTest(raw=raw[:60]):
                (self.tmp / "PREDICTED.json").write_bytes(raw)
                self.assertNotEqual(grade(self.tmp, self.tmp / "out").returncode, 0)
                self.assertFalse((self.tmp / "out").exists())

    def test_a_missing_file_is_an_error(self):
        self.assertNotEqual(grade(self.tmp, self.tmp / "out").returncode, 0)


if __name__ == "__main__":
    unittest.main()
