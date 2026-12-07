"""Write the run log after each scheduled check (called by .github/workflows/check.yml).

Adds one row to status/run-log.md (UTC time, result, new items sent, commands handled, error type,
link to the run) and replaces status/last-run.json with the latest run. The log keeps the newest rows
so that the file stays at MAX_LOG_LINES lines. Only error type names are written, never messages.

Usage:
  python3 run_log.py --report PATH --bot-outcome success --secrets-ready true --run-url URL
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

MAX_LOG_LINES = 200
ERROR_LIMIT = 60

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATUS_DIR = os.path.join(BASE_DIR, "status")
LOG_NAME = "run-log.md"
LAST_NAME = "last-run.json"

HEADER = [
    "# Bot run log",
    "",
    "One row per scheduled check, newest at the bottom. Times are UTC. The latest run is also in last-run.json.",
    "",
    "| UTC time | Result | New items sent | Commands handled | Error | Run |",
    "|---|---|---|---|---|---|",
]
ROW_START = re.compile(r"^\| \d{4}-\d{2}-\d{2} \d{2}:\d{2} \|")


def summarize(report, bot_outcome, secrets_ready):
    """Turn the bot's report and the workflow's step results into one summary dict.

    result is "fail" when something went wrong (errors), "warn" when only temporary problems happened
    (warnings, for example a Telegram read that failed after every try), and "ok" otherwise.
    """
    if secrets_ready == "false":
        return {"result": "fail", "items_sent": 0, "commands_handled": 0, "error": "MissingSecrets", "warning": ""}
    if report is None:
        return {"result": "fail", "items_sent": 0, "commands_handled": 0, "error": "RunStopped", "warning": ""}
    errors = sorted({clean_error(e) for e in report.get("errors", []) if clean_error(e)})
    if bot_outcome != "success" and not errors:
        errors = ["RunStopped"]
    warnings = sorted({clean_error(w) for w in report.get("warnings", []) if clean_error(w)})
    if errors:
        result = "fail"
    elif warnings:
        result = "warn"
    else:
        result = "ok"
    return {
        "result": result,
        "items_sent": int(report.get("items_sent", 0)),
        "commands_handled": int(report.get("commands_handled", 0)),
        "error": ", ".join(errors),
        "warning": ", ".join(warnings),
    }


def clean_error(value):
    """Keep only letters, digits and underscores, so an error name can never carry a message or a link."""
    return re.sub(r"[^A-Za-z0-9_]", "", str(value))[:ERROR_LIMIT]


def format_row(now, summary, run_url):
    run_cell = f"[open]({run_url})" if run_url else "-"
    return "| {time} | {result} | {items} | {commands} | {error} | {run} |".format(
        time=now.strftime("%Y-%m-%d %H:%M"),
        result=summary["result"],
        items=summary["items_sent"],
        commands=summary["commands_handled"],
        error=summary["error"] or (f"warning: {summary['warning']}" if summary.get("warning") else "-"),
        run=run_cell,
    )


def trim_rows(rows):
    """Keep the newest rows so the whole file has at most MAX_LOG_LINES lines."""
    keep = MAX_LOG_LINES - len(HEADER)
    return rows[-keep:] if keep > 0 else []


def read_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [line.rstrip("\n") for line in f if ROW_START.match(line)]


def write_text(path, text):
    """Write through a temporary file, so a half-written file is never left behind."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def read_report(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_status(status_dir, report, bot_outcome, secrets_ready, run_url, now=None):
    """Append the row to the log and replace last-run.json. Returns the summary that was written."""
    now = now or datetime.now(timezone.utc)
    summary = summarize(report, bot_outcome, secrets_ready)
    os.makedirs(status_dir, exist_ok=True)

    log_path = os.path.join(status_dir, LOG_NAME)
    rows = trim_rows(read_rows(log_path) + [format_row(now, summary, run_url)])
    write_text(log_path, "\n".join(HEADER + rows) + "\n")

    last = dict(summary, utc=now.strftime("%Y-%m-%dT%H:%M:%SZ"), run_url=run_url or "")
    write_text(os.path.join(status_dir, LAST_NAME), json.dumps(last, indent=2) + "\n")
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Write the run log for one scheduled check.")
    parser.add_argument("--report", required=True, help="the run report written by rss_bot.py")
    parser.add_argument("--bot-outcome", default="", help="result of the bot step: success, failure, skipped")
    parser.add_argument("--secrets-ready", default="", help="true or false, from the secrets check")
    parser.add_argument("--run-url", default="", help="link to this workflow run")
    parser.add_argument("--status-dir", default=DEFAULT_STATUS_DIR, help="folder for the log files")
    args = parser.parse_args(argv)

    report = read_report(args.report)
    summary = write_status(args.status_dir, report, args.bot_outcome, args.secrets_ready, args.run_url)
    print(f"Run log written: {summary['result']}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
