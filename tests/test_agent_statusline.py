"""scripts/agent_statusline.py, run as Claude Code runs it: JSON on stdin, a temporary HOME, fake rex, top and codex."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts" / "agent_statusline.py"


class AgentStatuslineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.tool("rex", 'echo "{\\"session_id\\": \\"session:$REX_BLOCK\\"}"')
        self.tool("top", "echo 'CPU usage: 20.0% user, 4.0% sys, 76.0% idle'")
        self.tool("memory_pressure", "echo 'System-wide memory free percentage: 59%'")
        self.tool("claude", "exit 0")
        self.now = time.time()

    def tool(self, name, script):
        (self.bin / name).write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        (self.bin / name).chmod(0o755)

    def data(self, session="one", percent=37, used=1000, **more):
        transcript = self.root / f"{session}.jsonl"
        transcript.write_text(json.dumps({"message": {"id": "m", "usage": {"input_tokens": used, "output_tokens": 500}}}) + "\n")
        return {"session_id": session, "transcript_path": str(transcript), "model": {"display_name": "Opus"},
                "workspace": {"current_dir": "/x/app"},
                "context_window": {"used_percentage": percent, "total_input_tokens": 74000}, **more}

    def run_it(self, data, place="A", columns=200):
        env = {"HOME": str(self.root), "PATH": f"{self.bin}:/usr/bin:/bin", "REX_BLOCK": place, "COLUMNS": str(columns)}
        r = subprocess.run([sys.executable, str(SCRIPT)], input=data if isinstance(data, str) else json.dumps(data),
                           env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.raw = r.stdout
        return re.sub(r"\033\[\d*m", "", r.stdout).splitlines()

    def test_the_session_and_the_machine_are_on_two_rows(self):
        limits = {"five_hour": {"used_percentage": 10, "resets_at": int(self.now) + 3600},
                  "seven_day": {"used_percentage": 85, "resets_at": int(self.now) + 5 * 86400}}
        rows = self.run_it(self.data(rate_limits=limits))
        self.assertEqual(rows[0], "Opus · app · ctx ███░░░░░ 37% (74.0K) · 計 1.5K")
        self.assertRegex(rows[1], r"^CPU 24% · MEM 41% · CC 5h 10% ↻\d\d:\d\d 週 85% ↻\d+/\d+$")
        self.assertIn("\033[31m85%", self.raw)
        self.assertIn("(74.0K) · 計 1.5K\n", self.raw)  # in no color
        self.assertEqual(len(rows), 2)

    def test_a_context_that_is_nearly_full_says_what_to_do(self):
        self.assertNotIn("/compact", self.run_it(self.data(percent=79))[0])
        self.assertIn("80% (74.0K) /compact か新しいセッションへ", self.run_it(self.data(percent=80))[0])
        self.assertIn("ctx --", self.run_it(self.data(percent=None))[0])

    def test_the_workspace_is_the_open_sessions_of_the_same_rex_session(self):
        self.assertNotIn("WS", self.run_it(self.data("one", used=1000))[0])
        self.run_it(self.data("elsewhere", used=9_000_000), place="B")
        self.assertIn("計 2.5K · WS 4.0K", self.run_it(self.data("two", used=2000))[0])
        old = self.now - 120  # closed: it draws no line any more
        os.utime(self.root / ".cache/agent-statusline/sessions/one.json", (old, old))
        self.assertNotIn("WS", self.run_it(self.data("two", used=2000))[0])

    def test_a_window_claude_code_sends_no_more_is_left_out(self):
        cache = self.root / ".cache/herdr/claude-rate-limits.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({"observed_at": self.now, "windows": {
            "5h": {"used_percent": 10, "resets_at": self.now - 9 * 86400}, "week": {"used_percent": 3, "resets_at": None}}}))
        self.assertTrue(self.run_it(self.data())[1].endswith("CC 週 3%"))

    def test_a_session_that_does_nothing_does_not_write_its_old_limits_again(self):
        def limits(percent):
            return {"seven_day": {"used_percentage": percent, "resets_at": int(self.now) + 5 * 86400}}
        idle, busy = self.data("idle", rate_limits=limits(10)), self.data("busy", rate_limits=limits(60))
        self.run_it(idle)
        self.run_it(busy)
        (self.root / ".cache/agent-statusline/machine.json").unlink()  # read again
        self.assertIn("週 60%", self.run_it(idle)[1])
        # a new answer is news, also with the same percentage
        cache = self.root / ".cache/herdr/claude-rate-limits.json"
        before = json.loads(cache.read_text())["observed_at"]
        with open(busy["transcript_path"], "a") as f:
            f.write(json.dumps({"message": {"id": "n", "usage": {"input_tokens": 7}}}) + "\n")
        self.run_it(busy)
        self.assertGreater(json.loads(cache.read_text())["observed_at"], before)

    def test_strange_input_and_caches_leave_the_rest_of_the_line(self):
        far = {"seven_day": {"used_percentage": 5, "resets_at": int(self.now) * 1000}}
        self.assertIn("週 5%", self.run_it(self.data(rate_limits=far))[1])
        self.assertIn("ctx --", self.run_it(json.dumps(self.data()).replace(": 37", ": NaN"))[0])
        data = self.data()
        data["workspace"]["current_dir"] = "/x/a\nb\x1b]0;T\x07\ud800"
        self.assertEqual(len(self.run_it(data)), 2)
        self.assertNotIn("\x1b]", self.raw)
        data = self.data()
        data["transcript_path"] = data["transcript_path"].replace("/one", "//one")
        self.assertIn("計 1.5K", self.run_it(data)[0])
        cache = self.root / ".cache/agent-statusline"
        for text in ("[]", '{"sessions": 3, "total": "x"}', '{"read_at": %f}' % (time.time() + 1), "{"):
            (cache / "machine.json").write_text(text)
            (cache / "sessions/one.json").write_text(text)
            rows = self.run_it(self.data())
            self.assertTrue(rows[0].startswith("Opus · app · ctx") and rows[1].startswith("CPU"), (text, rows))

    def test_what_a_stopped_run_left_is_removed(self):
        self.run_it(self.data())
        left = self.root / ".cache/agent-statusline/sessions/one.json.x.tmp"
        left.write_text("")
        os.utime(left, (self.now - 7200,) * 2)
        self.run_it(self.data())
        self.assertFalse(left.exists())

    def test_a_narrow_pane_gets_more_rows_and_bad_input_still_prints(self):
        rows = self.run_it(self.data(), columns=38)
        self.assertEqual(rows[:3], ["Opus · app", "ctx ███░░░░░ 37% (74.0K) · 計 1.5K", "CPU 24% · MEM 41%"])
        for bad in ("not json", "[]", '{"session_id": "../x", "transcript_path": "/none"}', '{"context_window": 3}'):
            self.assertEqual(self.run_it(bad), ["ctx --", "CPU 24% · MEM 41%"], bad)


if __name__ == "__main__":
    unittest.main()
