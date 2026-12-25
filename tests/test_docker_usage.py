"""Exercise docker.usage through Make and a local stand-in for the SSH host."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SSH = """#!/bin/sh
set -eu
[ "$1" = stub ]
shift
export FAKE_REMOTE=1
exec sh -c "$*"
"""

DOCKER = r"""#!/bin/sh
set -eu
[ "$FAKE_REMOTE" = 1 ]
case "$*" in
    'container ls --all --quiet --no-trunc')
        awk '{printf "%064d\n", NR}' "$HOME/rows"
        [ "$FAIL" != ls ] ;;
    'container inspect --size --format '*)
        shift 5
        [ "$#" -gt 0 ] && [ "$#" -eq "$(wc -l < "$HOME/rows")" ] || exit 2
        cat "$HOME/rows"
        [ "$FAIL" != inspect ] ;;
    *) exit 2 ;;
esac
"""


class DockerUsageTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.home / "repo"
        shutil.copytree(ROOT / "scripts", self.repo / "scripts")
        shutil.copyfile(ROOT / "Makefile", self.repo / "Makefile")
        for name, script in (("ssh", SSH), ("docker", DOCKER)):
            path = self.home / name
            path.write_text(script)
            path.chmod(0o700)

    def report(self, *rows, managed=False, fail="", invalid_sizes=False):
        (self.home / "rows").write_text("".join(row + "\n" for row in rows))
        target = ["DEPLOY_HOST=stub", "DEPLOY_PATH=/srv/example"]
        if managed:
            config = self.home / "chezmoi.toml"
            config.write_text(
                '[data.hosts.nas]\ndeploy_host = "stub"\ndeploy_path = "/srv/example"\n'
            )
            target = ["HOST=nas", f"HOMELAB_CONFIG={config}"]
        result = subprocess.run(
            ["make", "-s", "docker.usage", *target],
            cwd=self.repo,
            env=dict(
                HOME=str(self.home), PATH=f"{self.home}:{os.environ['PATH']}", FAIL=fail
            ),
            capture_output=True,
            text=True,
        )
        if fail or invalid_sizes:
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            if invalid_sizes:
                self.assertIn("Invalid Docker sizes", result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return [line.split() for line in result.stdout.splitlines() if line.strip()]

    def test_sorted_by_extra_including_rotated_logs(self):
        log = self.home / "container log.json"
        for suffix, size in (("", 512), (".1", 256), (".2.gz", 256), (".1.bak", 4096)):
            log.with_name(log.name + suffix).write_bytes(b"x" * size)
        table = self.report(
            "/quiet|exited|1073743360|1536|none|",
            f"/busy|running|1049600|1024|json-file|{log}",
            managed=True,
        )
        self.assertEqual(table[0], "CONTAINER STATE IMAGE WRITABLE LOGS EXTRA".split())
        self.assertEqual(table[1], "busy running 1.0MiB 1.0KiB 1.0KiB 2.0KiB".split())
        self.assertEqual(table[2], "quiet exited 1.0GiB 1.5KiB 0B 1.5KiB".split())
        self.assertEqual(table[3][-3:], ["2.5KiB", "1.0KiB", "3.5KiB"])

    def test_unknown_logs_preserve_known_bytes(self):
        log = self.home / "known.log"
        log.write_bytes(b"x" * 128)
        table = self.report(
            f"/known|running|1024|0|json-file|{log}",
            f"/missing|running|1024|512|json-file|{self.home}/absent",
            "/other|running|1024|256|journald|",
            "/new|created|1024|0|json-file|",
        )
        self.assertIn("missing running 512B 512B ? >=512B".split(), table)
        self.assertIn("other running 768B 256B ? >=256B".split(), table)
        self.assertIn("new created 1.0KiB 0B 0B 0B".split(), table)
        self.assertEqual(table[-1], "TOTAL 4 - 768B >=128B >=896B".split())

    def test_no_containers(self):
        self.assertEqual(self.report(), [["No", "containers."]])

    def test_unlistable_rotations_never_report_an_exact_total(self):
        directory = self.home / "logs"
        directory.mkdir()
        active = directory / "active.log"
        active.write_bytes(b"x" * 1024)
        (directory / "active.log.1").write_bytes(b"x" * 8192)
        directory.chmod(0o100)
        self.addCleanup(directory.chmod, 0o700)
        if os.access(directory, os.R_OK):
            self.skipTest("Current user can bypass directory permissions")
        table = self.report(f"/app|running|4096|512|json-file|{active}")
        self.assertEqual(table[1][-2:], ["?", ">=512B"])

    def test_docker_failure_despite_partial_output(self):
        for command in ("ls", "inspect"):
            with self.subTest(command=command):
                self.report("/partial|running|1024|0|none|", fail=command)

    def test_invalid_sizes_do_not_produce_a_partial_report(self):
        for sizes in ("0|1", "1024|-1", "<nil>|0"):
            with self.subTest(sizes=sizes):
                self.report(
                    "/valid|running|1024|128|none|",
                    f"/invalid|running|{sizes}|none|",
                    invalid_sizes=True,
                )
