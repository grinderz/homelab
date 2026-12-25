"""Exercise the dump loop with disposable storage and no database."""

import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


class DumpTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dumps = self.root / "dumps"
        script = Path(__file__).resolve().parents[1] / "scripts/dump.sh"
        (self.root / "loop").write_text(script.read_text().replace("/dumps", "./dumps"))
        self.stub("id", "echo 1000")
        # macOS does not ship timeout. Check its arguments and pass through.
        self.stub("timeout", 'test "$1 $2 $3" = "-k 10 900"\nshift 3\nexec "$@"')
        self.stub("pg_dump", "echo dump > ./dumps/.miniflux.dump.tmp")
        self.stub("pg_restore", "echo started > verify; exec sleep 30")

    def stub(self, name, body):
        command = self.root / name
        command.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        command.chmod(0o700)

    def run_loop(self, *args, **variables):
        proc = subprocess.Popen(
            ["/bin/sh", "loop", *args],
            cwd=self.root,
            start_new_session=True,
            env=dict(
                PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                KEEP=variables.pop("KEEP", "2"),
                **variables,
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def stop():
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()

        self.addCleanup(stop)
        return proc

    def wait_for(self, name, process):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and process.poll() is None:
            if (self.root / name).is_file():
                return
            time.sleep(0.02)
        self.fail(f"missing {name}, status {process.poll()}")

    def test_missing_storage(self):
        self.assertNotEqual(self.run_loop().wait(timeout=3), 0)
        self.assertFalse(self.dumps.exists())
        self.dumps.mkdir()
        untouched = self.dumps / ".miniflux.dump.tmp"
        untouched.write_text("wrong disk")
        self.assertNotEqual(self.run_loop(DUMP_MARKER=".volume").wait(timeout=3), 0)
        self.assertEqual(list(self.dumps.iterdir()), [untouched])
        self.assertEqual(untouched.read_text(), "wrong disk")

    def test_valid_dump_is_published_and_rotated(self):
        self.dumps.mkdir()
        (self.dumps / ".volume").touch()
        for day in range(1, 11):
            (self.dumps / f"miniflux-2001-01-{day:02d}.dump").write_text("old")
        self.stub("pg_restore", 'test -s "$3"')
        self.stub("sleep", 'test "$1" = 1h\ntouch published\nexec /bin/sleep 30')
        proc = self.run_loop(DUMP_MARKER=".volume", KEEP="08")
        self.wait_for("published", proc)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=3), 0)
        files = sorted(self.dumps.glob("miniflux-*.dump"))
        self.assertEqual(len(files), 8)
        self.assertEqual(files[0].name, "miniflux-2001-01-04.dump")
        self.assertEqual(files[-1].read_text(), "dump\n")
        self.assertFalse((self.dumps / ".miniflux.dump.tmp").exists())

    def test_manual_archives_do_not_affect_rotation_or_health(self):
        self.dumps.mkdir()
        manual = self.dumps / "miniflux-before-upgrade.dump"
        manual.write_text("manual")
        previous = self.dumps / "miniflux-2001-01-01.dump"
        previous.write_text("old")
        os.utime(previous, (1_000_000_000, 1_000_000_000))
        self.assertNotEqual(self.run_loop("--healthcheck").wait(timeout=3), 0)
        self.stub("pg_restore", 'test -s "$3"')
        self.stub("sleep", 'test "$1" = 1h\ntouch published\nexec /bin/sleep 30')
        proc = self.run_loop(KEEP="1")
        self.wait_for("published", proc)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertFalse(previous.exists())
        self.assertEqual(manual.read_text(), "manual")
        self.assertEqual(self.run_loop("--healthcheck").wait(timeout=3), 0)
        daily = next(self.dumps.glob("miniflux-????-??-??.dump"))
        self.assertEqual(daily.read_text(), "dump\n")
        daily.write_bytes(b"")
        self.assertNotEqual(self.run_loop("--healthcheck").wait(timeout=3), 0)

    def test_future_dumps_cannot_displace_today_or_pass_health(self):
        self.dumps.mkdir()
        future = self.dumps / "miniflux-2099-01-01.dump"
        future.write_text("future")
        previous = self.dumps / "miniflux-2001-01-01.dump"
        previous.write_text("clock skew")
        tomorrow = time.time() + 86400
        os.utime(previous, (tomorrow, tomorrow))
        self.assertNotEqual(self.run_loop("--healthcheck").wait(timeout=3), 0)
        self.stub("pg_restore", 'test -s "$3"')
        self.stub("sleep", 'test "$1" = 1h\ntouch published\nexec /bin/sleep 30')
        proc = self.run_loop(KEEP="1")
        self.wait_for("published", proc)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(future.read_text(), "future")
        self.assertEqual(self.run_loop("--healthcheck").wait(timeout=3), 0)

    def test_old_file_for_today_is_replaced_only_after_validation(self):
        self.dumps.mkdir()
        self.stub("date", "echo 2020-04-25")
        today = self.dumps / "miniflux-2020-04-25.dump"
        today.write_text("stale")
        os.utime(today, (1_000_000_000, 1_000_000_000))
        self.stub("sleep", "touch slept\nexec /bin/sleep 30")
        for valid in (False, True):
            self.stub("pg_restore", "true" if valid else "false")
            proc = self.run_loop()
            self.wait_for("slept", proc)
            proc.terminate()
            self.assertEqual(proc.wait(timeout=3), 0)
            self.assertEqual(today.read_text(), "dump\n" if valid else "stale")
            (self.root / "slept").unlink()

    def test_existing_link_cannot_redirect_a_new_dump(self):
        self.dumps.mkdir()
        target = self.root / "other"
        target.write_text("private")
        (self.dumps / ".miniflux.dump.tmp").symlink_to(target)
        self.assertNotEqual(self.run_loop().wait(timeout=3), 0)
        self.assertEqual(target.read_text(), "private")

    def test_stop_during_validation(self):
        self.dumps.mkdir()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                (self.root / "verify").unlink(missing_ok=True)
                proc = self.run_loop()
                self.wait_for("verify", proc)
                proc.send_signal(sig)
                self.assertEqual(proc.wait(timeout=3), 0)
                self.assertEqual(list(self.dumps.iterdir()), [])

    def test_failed_validation_retries_without_publishing(self):
        self.dumps.mkdir()
        self.stub(
            "timeout",
            'test "$1 $2 $3" = "-k 10 900"\nshift 3\n'
            'if [ "$1" = pg_restore ]; then exit 124; fi\nexec "$@"',
        )
        self.stub("sleep", 'test "$1" = 5m\ntouch retry\nexec /bin/sleep 30')
        proc = self.run_loop()
        self.wait_for("retry", proc)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=3), 0)
        self.assertEqual(list(self.dumps.iterdir()), [])
