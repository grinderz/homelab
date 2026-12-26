"""Test the workstation gate without SSH, a scheduler, or a Docker daemon."""

import io
import json
import os
import shlex
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import backup_preflight as preflight
    import deploy

HEADER = "Authorization: Basic cHJpdmF0ZS12YWx1ZQ==\n"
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


class DispatchTest(unittest.TestCase):
    def setUp(self):
        env = dict(
            DEPLOY_HOST="stub",
            DEPLOY_PATH="/srv/test",
            DEPLOY_SSH="mock",
            HOST="test",
            HOMELAB_CONFIG="mock",
            STACKS="backrest",
        )
        self.settings = {
            "deploy_path": env["DEPLOY_PATH"],
            "backrest": {"APPDATA_DIR": "/apps"},
            "komodo": {"BACKUP_DIR": "/dumps", "DATA_DIR": "/komodo"},
            "backrest_komodo": True,
            "backrest_seed": {"admin_entry": "test/admin"},
        }
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(
            patch.object(deploy, "compose_settings", return_value=self.settings)
        )
        self.enterContext(redirect_stdout(io.StringIO()))
        self.reader = self.enterContext(
            patch("backrest_auth.credentials", return_value=(b"test", "unused"))
        )
        result = subprocess.CompletedProcess([], 0, response(), b"")
        self.run = self.enterContext(patch("subprocess.run", return_value=result))

    def test_preflight_and_update_use_only_the_selected_hosts_account(self):
        for komodo, enabled in ((True, True), (False, True), (False, False)):
            self.settings["backrest_komodo"] = komodo
            if not enabled:
                self.settings.pop("backrest_seed")
            for target in ("backup.preflight", "update.backrest"):
                with self.subTest(target=target, enabled=enabled, komodo=komodo):
                    os.environ["BACKREST_ADMIN_ENTRY"] = "another-host"
                    self.run.reset_mock()
                    self.reader.reset_mock()
                    deploy.main(target)
                    calls = self.run.call_args_list
                    if target == "update.backrest":
                        pull, probe, start = calls
                        self.assertIn("docker compose pull", pull.args[0][-1])
                        self.assertIn("scripts/up.sh", start.args[0][-1])
                    else:
                        (probe,) = calls
                    self.assertEqual(
                        probe.args[0][-1].endswith("--require-auth"), enabled
                    )
                    if enabled:
                        self.reader.assert_called_once_with("test/admin")
                        self.assertEqual(
                            probe.kwargs["input"],
                            b"Authorization: Basic YWRtaW46dGVzdA==\n",
                        )
                    else:
                        self.reader.assert_not_called()
                        self.assertEqual(probe.kwargs["input"], b"")

    def test_configure_checks_storage_and_forwards_managed_mounts(self):
        self.settings["komodo"]["DATA_DIR"] = "/apps/komodo"
        with self.assertRaisesRegex(SystemExit, "APPDATA_DIR"):
            deploy.main("backup.configure")
        self.run.assert_not_called()
        self.settings["komodo"]["DATA_DIR"] = "/komodo"
        deploy.main("backup.configure")
        env = self.run.call_args.kwargs["env"]
        self.assertEqual(env["BACKREST_ADMIN_ENTRY"], "test/admin")
        self.assertEqual(
            json.loads(env["KOMODO_BACKUP_MOUNTS"]),
            {
                "/dumps": "/userdata/komodo/dumps",
                "/komodo/agent-keys": "/userdata/komodo/agent-keys",
            },
        )
        self.settings.pop("backrest_komodo")
        self.settings.pop("backrest_seed")
        deploy.main("backup.configure")
        env = self.run.call_args.kwargs["env"]
        self.assertEqual(env["BACKREST_ADMIN_ENTRY"], "")
        self.assertEqual(json.loads(env["KOMODO_BACKUP_MOUNTS"]), {})

    def test_missing_or_invalid_admin_stops_all_three_targets_before_ssh(self):
        for seed in ({}, {"admin_entry": ""}, {"admin_entry": 7}):
            self.settings["backrest_seed"] = seed
            for target in ("backup.preflight", "backup.configure", "update.backrest"):
                with (
                    self.subTest(target=target, seed=seed),
                    self.assertRaisesRegex(SystemExit, "admin_entry"),
                ):
                    deploy.main(target)
        self.run.assert_not_called()
        self.reader.assert_not_called()


class QueueTest(unittest.TestCase):
    def test_idle_finished_and_pending(self):
        for items in ([], [{"status": status} for status in preflight.FINISHED]):
            report, deadline = preflight.check_queue(queue(*items), CLOCK)
            self.assertIn("No active or pending", report)
            self.assertIsNone(deadline)
        items = [pending(LIMIT + i) for i in (40, 50, 20, 10)] + [pending(str(LIMIT))]
        report, deadline = preflight.check_queue(queue(*items), CLOCK)
        self.assertIn("5 pending. Next start in 30 minutes", report)
        self.assertEqual(deadline, NOW)

    def test_first_start_controls_window_even_without_a_plan_id(self):
        for start in (LIMIT - 1, NOW, NOW - 1):
            raw = queue(pending(LIMIT + 1), pending(str(start)), pending(LIMIT))
            with (
                self.subTest(start=start),
                self.assertRaisesRegex(SystemExit, "30 minutes"),
            ):
                preflight.check_queue(raw, CLOCK)

    def test_older_in_progress_job_blocks_the_update(self):
        raw = queue(
            {"status": "STATUS_INPROGRESS"},
            *[{"status": "STATUS_SUCCESS"}] * 200,
            pending(LIMIT),
        )
        with self.assertRaisesRegex(SystemExit, "1 active"):
            preflight.check_queue(raw, CLOCK)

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
                preflight.check_queue(raw, CLOCK)
        for clock in (b"", CLOCK[:-3], b"0", b"1798208800%3N"):
            with self.subTest(clock=clock), self.assertRaises(SystemExit):
                preflight.check_queue(queue(pending(LIMIT)), clock)


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.header = self.enterContext(
            patch.object(preflight, "curl_header", return_value=HEADER)
        )

    def test_probe_uses_configured_ssh_and_keeps_operations_private(self):
        done = {"status": "STATUS_SUCCESS", "path": "private-value"}
        result = subprocess.CompletedProcess([], 0, response(done, pending(LIMIT)), b"")
        with (
            patch("subprocess.run", return_value=result) as run,
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(preflight.check(REMOTE), NOW)
        self.assertIn("passed", out.getvalue())
        self.assertNotIn("private-value", out.getvalue())
        argv = run.call_args.args[0]
        self.assertEqual(argv[:-1], [*REMOTE.ssh, REMOTE.host])
        self.assertIn("root='/srv/my lab'", argv[-1])
        self.assertIn('cd "$root/backrest"', argv[-1])
        probe = (ROOT / "scripts/backup-preflight.sh").read_text()
        self.assertEqual(
            shlex.split(argv[-1])[-5:],
            ["bash", "-c", probe, "preflight", "--require-auth"],
        )
        self.assertEqual(run.call_args.kwargs["input"], HEADER.encode())
        self.assertNotIn(HEADER.split()[-1], " ".join(argv) + out.getvalue())

    def test_empty_header_keeps_the_same_queue_check(self):
        self.header.return_value = ""
        result = subprocess.CompletedProcess([], 0, response(pending(NOW)), b"")
        with (
            patch("subprocess.run", return_value=result) as run,
            self.assertRaisesRegex(SystemExit, "30 minutes"),
        ):
            preflight.check(REMOTE)
        self.assertEqual(run.call_args.kwargs["input"], b"")
        self.assertEqual(shlex.split(run.call_args.args[0][-1])[-1], "preflight")

    def test_missing_credential_stops_before_ssh(self):
        self.header.side_effect = SystemExit("Missing credential")
        with (
            patch("subprocess.run") as run,
            self.assertRaisesRegex(SystemExit, "Missing credential"),
        ):
            preflight.check(REMOTE)
        run.assert_not_called()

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
            result = subprocess.CompletedProcess(
                [], code, output, HEADER.encode() + b"private-value"
            )
            with (
                self.subTest(code=code, output=output),
                patch("subprocess.run", return_value=result),
                redirect_stdout(io.StringIO()) as out,
                self.assertRaises(SystemExit) as exc,
            ):
                preflight.check(REMOTE)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("private-value", str(exc.exception))
            self.assertNotIn(HEADER.split()[-1], str(exc.exception))

    def test_timeout_and_probe_diagnostic(self):
        error = subprocess.TimeoutExpired("private-value", 45)
        with (
            patch("subprocess.run", side_effect=error),
            self.assertRaisesRegex(SystemExit, "timed out"),
        ):
            preflight.check(REMOTE)
        result = subprocess.CompletedProcess(
            [], 1, b"", b"private-value\nBackrest preflight: Check recovery.\n"
        )
        with (
            patch("subprocess.run", return_value=result),
            self.assertRaises(SystemExit) as exc,
        ):
            preflight.check(REMOTE)
        self.assertEqual(str(exc.exception), "Backrest preflight: Check recovery.")
