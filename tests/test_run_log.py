"""Offline tests for run_log.py: the log row, the 200-line limit and the last-run file. No network."""

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import run_log  # noqa: E402

RUN_URL = "https://github.com/example/repo/actions/runs/123"
NOW = dt.datetime(2026, 12, 7, 12, 35, 9, tzinfo=dt.timezone.utc)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class SummaryTests(unittest.TestCase):
    def test_clean_run_is_ok(self):
        s = run_log.summarize({"items_sent": 2, "commands_handled": 1, "errors": []}, "success", "true")
        self.assertEqual(s, {"result": "ok", "items_sent": 2, "commands_handled": 1, "error": "", "warning": ""})

    def test_temporary_read_failure_is_a_warning_not_a_failure(self):
        report = {"items_sent": 3, "commands_handled": 0, "errors": [], "warnings": ["TelegramNetworkError"]}
        s = run_log.summarize(report, "success", "true")
        self.assertEqual((s["result"], s["error"], s["warning"]), ("warn", "", "TelegramNetworkError"))

    def test_real_error_beats_a_warning(self):
        report = {"errors": ["TelegramError"], "warnings": ["TelegramNetworkError"]}
        s = run_log.summarize(report, "failure", "true")
        self.assertEqual((s["result"], s["error"]), ("fail", "TelegramError"))

    def test_warning_row_shows_the_warning_name(self):
        row = run_log.format_row(NOW, {"result": "warn", "items_sent": 2, "commands_handled": 0, "error": "",
                                        "warning": "TelegramNetworkError"}, "")
        self.assertEqual(row, "| 2026-12-07 12:35 | warn | 2 | 0 | warning: TelegramNetworkError | - |")

    def test_error_types_are_listed_once_and_sorted(self):
        report = {"items_sent": 0, "commands_handled": 0, "errors": ["TelegramError", "ValueError", "TelegramError"]}
        s = run_log.summarize(report, "failure", "true")
        self.assertEqual(s["result"], "fail")
        self.assertEqual(s["error"], "TelegramError, ValueError")

    def test_missing_secrets_is_a_failure(self):
        s = run_log.summarize(None, "skipped", "false")
        self.assertEqual((s["result"], s["error"]), ("fail", "MissingSecrets"))

    def test_missing_report_is_a_failure(self):
        s = run_log.summarize(None, "failure", "true")
        self.assertEqual((s["result"], s["error"]), ("fail", "RunStopped"))

    def test_failed_step_without_error_still_fails(self):
        s = run_log.summarize({"items_sent": 0, "commands_handled": 0, "errors": []}, "cancelled", "true")
        self.assertEqual((s["result"], s["error"]), ("fail", "RunStopped"))

    def test_error_names_keep_only_plain_letters(self):
        report = {"errors": ["bot123:AAbb/cc https://x.example?token=1 Value Error"]}
        s = run_log.summarize(report, "failure", "true")
        self.assertEqual(s["error"], "bot123AAbbcchttpsxexampletoken1ValueError")
        self.assertNotIn(":", s["error"])
        self.assertNotIn("/", s["error"])
        self.assertNotIn(" ", s["error"])


class RowTests(unittest.TestCase):
    def test_row_has_utc_time_result_counts_error_and_link(self):
        row = run_log.format_row(NOW, {"result": "ok", "items_sent": 3, "commands_handled": 0, "error": ""}, RUN_URL)
        self.assertEqual(row, f"| 2026-12-07 12:35 | ok | 3 | 0 | - | [open]({RUN_URL}) |")

    def test_row_without_link_uses_a_dash(self):
        row = run_log.format_row(NOW, {"result": "fail", "items_sent": 0, "commands_handled": 0,
                                        "error": "MissingSecrets"}, "")
        self.assertEqual(row, "| 2026-12-07 12:35 | fail | 0 | 0 | MissingSecrets | - |")


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.status = os.path.join(self.folder, "status")
        self.log_path = os.path.join(self.status, run_log.LOG_NAME)
        self.last_path = os.path.join(self.status, run_log.LAST_NAME)

    def test_first_write_creates_header_row_and_last_run(self):
        report = {"items_sent": 1, "commands_handled": 2, "errors": []}
        summary = run_log.write_status(self.status, report, "success", "true", RUN_URL, now=NOW)
        self.assertEqual(summary["result"], "ok")
        lines = read(self.log_path).splitlines()
        self.assertEqual(lines[0], "# Bot run log")
        self.assertEqual(lines[-1], f"| 2026-12-07 12:35 | ok | 1 | 2 | - | [open]({RUN_URL}) |")
        last = json.loads(read(self.last_path))
        self.assertEqual(last["utc"], "2026-12-07T12:35:09Z")
        self.assertEqual(last["result"], "ok")
        self.assertEqual(last["items_sent"], 1)
        self.assertEqual(last["commands_handled"], 2)
        self.assertEqual(last["run_url"], RUN_URL)
        self.assertFalse(os.path.exists(self.log_path + ".tmp"))

    def test_rows_append_and_the_log_keeps_at_most_200_lines(self):
        ok = {"items_sent": 0, "commands_handled": 0, "errors": []}
        for i in range(260):
            when = NOW + dt.timedelta(minutes=5 * i)
            run_log.write_status(self.status, ok, "success", "true", RUN_URL, now=when)
        lines = read(self.log_path).splitlines()
        self.assertLessEqual(len(lines), run_log.MAX_LOG_LINES)
        rows = [line for line in lines if line.startswith("| 20")]
        self.assertEqual(len(rows), run_log.MAX_LOG_LINES - len(run_log.HEADER))
        newest = NOW + dt.timedelta(minutes=5 * 259)
        self.assertTrue(rows[-1].startswith("| " + newest.strftime("%Y-%m-%d %H:%M") + " |"))
        self.assertEqual(lines[:len(run_log.HEADER)], run_log.HEADER)

    def test_failed_run_is_logged_with_its_error_type(self):
        run_log.write_status(self.status, None, "failure", "true", RUN_URL, now=NOW)
        last = json.loads(read(self.last_path))
        self.assertEqual((last["result"], last["error"]), ("fail", "RunStopped"))
        self.assertIn("| fail | 0 | 0 | RunStopped |", read(self.log_path))

    def test_command_line_reads_the_report_file(self):
        report_path = os.path.join(self.folder, "report.json")
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump({"items_sent": 4, "commands_handled": 0, "errors": []}, f)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = run_log.main(["--report", report_path, "--bot-outcome", "success",
                                 "--secrets-ready", "true", "--run-url", RUN_URL, "--status-dir", self.status])
        self.assertEqual(code, 0)
        self.assertIn("ok", out.getvalue())
        self.assertEqual(json.loads(read(self.last_path))["items_sent"], 4)

    def test_command_line_without_report_file_still_writes_a_failure(self):
        code = run_log.main(["--report", os.path.join(self.folder, "missing.json"), "--bot-outcome", "failure",
                             "--secrets-ready", "true", "--status-dir", self.status])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(read(self.last_path))["error"], "RunStopped")


if __name__ == "__main__":
    unittest.main()
