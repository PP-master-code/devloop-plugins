"""Tests for plugins/devloop-hub/scripts/review-runner.ps1 with a fake `claude` that answers from a script."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "plugins" / "devloop-hub" / "scripts" / "review-runner.ps1"
FAKE = """
$calls = Join-Path $env:FAKE_DIR 'calls'
Add-Content $calls 'x'
$n = @(Get-Content $calls).Count
$answers = @(Get-ChildItem $env:FAKE_DIR -Filter '*.txt' | Sort-Object Name)
$file = $answers[[Math]::Min($n, $answers.Count) - 1]
Get-Content $file.FullName
exit [int]($file.BaseName -split '_')[1]
"""
DONE = "REVIEW_DONE\nproj M1 pass\nno findings; the usage limit reached branch is fine, no job left behind"


@unittest.skipUnless(shutil.which("pwsh"), "pwsh is not installed")
class ReviewRunner(unittest.TestCase):
    def run_runner(self, answers: list[tuple[int, str]], *args: str, timeout: float = 60):
        """answers: (exit code, text) per call, the last one repeats. Returns exit code (None = still running), log, calls."""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "claude.ps1").write_text(FAKE)
            for i, (code, text) in enumerate(answers):
                (Path(tmp) / f"{i:02}_{code}.txt").write_text(text)
            log = Path(tmp) / "runner.log"
            env = dict(os.environ, FAKE_DIR=tmp, PATH=tmp + os.pathsep + os.environ["PATH"])
            proc = subprocess.Popen(["pwsh", "-NoProfile", "-File", str(RUNNER), "-Log", str(log), *args], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                code = proc.wait(timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                code = None
            calls = Path(tmp) / "calls"
            return (code, log.read_text(encoding="utf-8") if log.exists() else "",
                    len(calls.read_text().split()) if calls.exists() else 0)

    def test_marked_reviews_count_and_follow_each_other(self):
        code, log, calls = self.run_runner([(0, DONE)], "-MaxReviews", "3", "-WaitMinutes", "5")
        self.assertEqual((code, calls), (0, 3), log)
        self.assertIn("reviews done: 3", log)

    def test_answer_without_marker_pauses(self):
        """Hub tools missing, a question back or an old /hub-review: no review, and no tight loop."""
        for text in ("The hub tools are not available in this session.", "Should I print REVIEW_DONE now?"):
            with self.subTest(text=text):
                code, log, calls = self.run_runner([(0, text)], "-MaxReviews", "2", "-WaitMinutes", "5", timeout=8)
                self.assertEqual((code, calls), (None, 1), log)
                self.assertIn("NOT CONFIRMED", log)

    def test_usage_limit_is_no_failure(self):
        limit = (1, "You've hit your session limit - resets 3pm")
        code, log, calls = self.run_runner([limit] * 6 + [(0, DONE)], "-MaxReviews", "1", "-WaitMinutes", "0")
        self.assertEqual((code, calls), (0, 7), log)
        self.assertNotIn("FAILED", log)

    def test_usage_limit_pauses(self):
        code, log, calls = self.run_runner([(1, "Claude usage limit reached")], "-WaitMinutes", "5", timeout=8)
        self.assertEqual((code, calls), (None, 1), log)

    def test_failures_still_stop(self):
        code, log, calls = self.run_runner([(1, "boom")], "-WaitMinutes", "0", "-MaxFailures", "3")
        self.assertEqual((code, calls), (1, 3), log)

    def test_once(self):
        self.assertEqual(self.run_runner([(0, "NO_REVIEW_JOB")], "-Once")[0], 0)
        self.assertEqual(self.run_runner([(0, DONE)], "-Once")[0], 0)
        self.assertEqual(self.run_runner([(0, "no hub tools here")], "-Once")[0], 1)


if __name__ == "__main__":
    unittest.main()
