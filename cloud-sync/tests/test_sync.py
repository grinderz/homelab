"""Run one mirror job with disposable history and offline command stubs."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/sync.sh"


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Map container mounts into the test directory, including find's prune root.
        script = SCRIPT.read_text()
        for mount in ("data", "history", "config"):
            script = script.replace(f"/{mount}/", f"./{mount}/")
        (self.root / "sync").write_text(script)
        self.history = self.root / "history/cloud"
        self.old = self.history / "2001-01-01"
        self.old.mkdir(parents=True)
        (self.old / "original").write_text("saved")
        os.utime(self.old, (1_000_000_000, 1_000_000_000))
        self.stub("flock", 'exit "$LOCK_RC"')
        self.stub("rclone", 'echo "$*" >> calls\nexit "$SYNC_RC"')
        self.stub("sleep", 'echo "sleep $1" >> calls')
        self.stub(
            "wget",
            """
case "$*" in
    *tag=primary*)  echo primary >> calls; exit "$PRIMARY_RC" ;;
    *tag=fallback*) echo fallback >> calls; exit "$FALLBACK_RC" ;;
    *) for arg do last=$arg; done
       echo "$last" >> calls; exit "$HEARTBEAT_RC" ;;
esac
""",
        )

    def stub(self, name, body):
        command = self.root / name
        command.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        command.chmod(0o700)

    def sync(self, rc=0, remote="cloud", **overrides):
        env = dict(
            PATH=str(self.root) + os.pathsep + os.environ["PATH"],
            HISTORY_DAYS="7",
            HEARTBEAT_URL="https://monitor.invalid/%s",
            NOTIFY_URL="https://notify.invalid/",
            LOCK_RC="0",
            SYNC_RC=str(rc),
            PRIMARY_RC="0",
            FALLBACK_RC="0",
            HEARTBEAT_RC="0",
        )
        result = subprocess.run(
            ["sh", "sync", remote],
            cwd=self.root,
            env=env | overrides,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, rc, result.stderr)
        calls = self.root / "calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def test_busy_skips_everything(self):
        self.assertEqual(self.sync(LOCK_RC="1"), [])
        self.assertTrue(self.old.exists())

    def test_only_success_rotates_expired_history(self):
        recent = self.history / "2020-01-01"
        recent.mkdir()
        manual = self.history / "manual"
        manual.mkdir()
        os.utime(manual, (1_000_000_000, 1_000_000_000))
        command, heartbeat = self.sync()
        self.assertTrue(command.startswith("sync cloud: ./data/cloud "))
        self.assertIn("--backup-dir ./history/cloud/", command)
        self.assertEqual(
            unquote(heartbeat), "https://monitor.invalid/cloud?success=true&error=rc=0"
        )
        self.assertFalse(self.old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(manual.exists())

    def test_sync_failure_keeps_history_and_reports_failure(self):
        calls = self.sync(rc=7)
        self.assertEqual((self.old / "original").read_text(), "saved")
        self.assertEqual(calls[1], "primary")
        self.assertEqual(
            unquote(calls[2]), "https://monitor.invalid/cloud?success=false&error=rc=7"
        )

    def test_notification_failures_cannot_mask_sync_status(self):
        calls = self.sync(rc=12, PRIMARY_RC="1", FALLBACK_RC="1", HEARTBEAT_RC="1")
        self.assertEqual(calls[1:-1], ["primary", "sleep 5", "primary", "fallback"])
        self.assertIn("cloud?success=false", calls[-1])
        log = (self.history / "sync.log").read_text()
        self.assertIn("notify failed", log)
        self.assertIn("heartbeat failed", log)
        self.assertTrue(self.old.exists())

    def test_empty_notify_url_keeps_failure_heartbeat(self):
        command, heartbeat = self.sync(rc=7, NOTIFY_URL="")
        self.assertTrue(command.startswith("sync cloud: "))
        self.assertIn("cloud?success=false", heartbeat)

    def test_only_the_gatus_heartbeat_uses_the_normalized_remote(self):
        remote = "Dot_Photos.1"
        prefix = "https://monitor.invalid/api/v1/endpoints/cloud-sync_"
        command, heartbeat = self.sync(
            remote=remote, HEARTBEAT_URL=prefix + "%s/external"
        )
        self.assertTrue(command.startswith("sync Dot_Photos.1: ./data/Dot_Photos.1 "))
        self.assertIn("--backup-dir ./history/Dot_Photos.1/", command)
        self.assertEqual(
            unquote(heartbeat), prefix + "dot-photos-1/external?success=true&error=rc=0"
        )

    def test_gatus_lookup_receives_the_original_non_ascii_letters(self):
        prefix = "https://monitor.invalid/api/v1/endpoints/cloud_"
        command, heartbeat = self.sync(
            remote="Dot_ФОТО.1", HEARTBEAT_URL=prefix + "%s/external"
        )
        self.assertIn("Dot_ФОТО.1:", command)
        self.assertIn(prefix + "dot-ФОТО-1/external?", heartbeat)

    def test_other_callbacks_keep_the_original_remote(self):
        _, heartbeat = self.sync(remote="Dot_Photos.1")
        self.assertIn("/Dot_Photos.1?success=true", heartbeat)
