"""Test the workstation gate without SSH, a scheduler, or a Docker daemon."""

import io
import json
import runpy
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODULE = runpy.run_path(str(ROOT / "scripts/backup_preflight.py"))
NOW = 1798208800000
CLOCK = str(NOW).encode()
LIMIT = NOW + 30 * 60 * 1000
SUMMARY = b"backrest v1.15.1 healthy\nquiesce 0.2.0 healthy\n"
REMOTE = SimpleNamespace(
    ssh=["ssh", "-F", "my config"], host="stub", root="/srv/my lab"
)


def pending(start):
    return {"status": "STATUS_PENDING", "unixTimeStartMs": start}


def queue(*items):
    return json.dumps({"operations": items}).encode()


def response(*items):
    return b"\0".join([SUMMARY, queue(*items), CLOCK, b""])


class QueueTest(unittest.TestCase):
    def test_idle_finished_and_pending(self):
        for items in ([], [{"status": status} for status in MODULE["FINISHED"]]):
            report, deadline = MODULE["check_queue"](queue(*items), CLOCK)
            self.assertIn("No active or pending", report)
            self.assertIsNone(deadline)
        items = [pending(LIMIT + i) for i in (40, 50, 20, 10)] + [pending(str(LIMIT))]
        report, deadline = MODULE["check_queue"](queue(*items), CLOCK)
        self.assertIn("5 pending. Next start in 30 minutes", report)
        self.assertEqual(deadline, NOW)

    def test_first_start_controls_window_even_without_a_plan_id(self):
        for start in (LIMIT - 1, NOW, NOW - 1):
            raw = queue(pending(LIMIT + 1), pending(str(start)), pending(LIMIT))
            with (
                self.subTest(start=start),
                self.assertRaisesRegex(SystemExit, "30 minutes"),
            ):
                MODULE["check_queue"](raw, CLOCK)

    def test_older_in_progress_job_blocks_the_update(self):
        raw = queue(
            {"status": "STATUS_INPROGRESS"},
            *[{"status": "STATUS_SUCCESS"}] * 200,
            pending(LIMIT),
        )
        with self.assertRaisesRegex(SystemExit, "1 active"):
            MODULE["check_queue"](raw, CLOCK)

    def test_bad_or_unknown_data_blocks_the_update(self):
        for raw in (
            b"",
            b"{}",
            b'{"operations":{}}',
            b'{"operations":[',
            queue(None),
            queue({}),
            queue({"status": "STATUS_PENDING"}),
            queue({"status": "STATUS_UNKNOWN"}),
            queue({"status": None}),
            *(queue(pending(t)) for t in (True, None, 0, "0", -1, "1e13", 3.14, 2**63)),
        ):
            with (
                self.subTest(raw=raw),
                self.assertRaisesRegex(SystemExit, "Cannot verify"),
            ):
                MODULE["check_queue"](raw, CLOCK)
        for clock in (b"", CLOCK[:-3], b"0", b"1798208800%3N"):
            with self.subTest(clock=clock), self.assertRaises(SystemExit):
                MODULE["check_queue"](queue(pending(LIMIT)), clock)


class ProbeTest(unittest.TestCase):
    def test_probe_uses_configured_ssh_and_keeps_operations_private(self):
        done = {"status": "STATUS_SUCCESS", "path": "private-value"}
        result = subprocess.CompletedProcess([], 0, response(done, pending(LIMIT)), b"")
        with (
            patch("subprocess.run", return_value=result) as run,
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(MODULE["check"](REMOTE), NOW)
        self.assertIn("passed", out.getvalue())
        self.assertNotIn("private-value", out.getvalue())
        argv = run.call_args.args[0]
        self.assertEqual(argv[:-1], [*REMOTE.ssh, REMOTE.host])
        self.assertIn("root='/srv/my lab'", argv[-1])
        self.assertIn('cd "$root/backrest"', argv[-1])
        self.assertEqual(
            run.call_args.kwargs["input"],
            (ROOT / "scripts/backup-preflight.sh").read_bytes(),
        )

    def test_bad_ssh_output_must_not_look_like_a_pass_or_leak_data(self):
        data = response(pending(LIMIT))
        for code, output in (
            (1, data),
            (0, data[:-1]),
            (0, data[:-4]),
            (0, data + b"private-value"),
            (0, b"private-value" + data),
            (0, data.replace(SUMMARY, b"")),
            (0, data.replace(b'"operations"', b'"private-value"')),
        ):
            result = subprocess.CompletedProcess([], code, output, b"private-value")
            with (
                self.subTest(code=code, output=output),
                patch("subprocess.run", return_value=result),
                redirect_stdout(io.StringIO()) as out,
                self.assertRaises(SystemExit) as exc,
            ):
                MODULE["check"](REMOTE)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("private-value", str(exc.exception))

    def test_timeout_and_probe_diagnostic(self):
        error = subprocess.TimeoutExpired("private-value", 45)
        with (
            patch("subprocess.run", side_effect=error),
            self.assertRaisesRegex(SystemExit, "timed out"),
        ):
            MODULE["check"](REMOTE)
        result = subprocess.CompletedProcess(
            [], 1, b"", b"private-value\nBackrest preflight: Check recovery.\n"
        )
        with (
            patch("subprocess.run", return_value=result),
            self.assertRaises(SystemExit) as exc,
        ):
            MODULE["check"](REMOTE)
        self.assertEqual(str(exc.exception), "Backrest preflight: Check recovery.")
