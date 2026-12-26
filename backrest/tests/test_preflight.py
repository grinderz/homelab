"""Exercise Backrest's read-only upgrade checks against a fake Docker host."""

import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/backup-preflight.sh"
OWNER = "a" * 64
GUARD = "b" * 64
OWNER_MOUNTS = (
    "/run/quiesce volume lab_quiesce-control false\n"
    "/var/lib/backup-hooks volume lab_quiesce-tickets true"
)
GUARD_MOUNTS = (
    "/run/quiesce volume lab_quiesce-control true\n"
    "/var/lib/quiesce volume lab_quiesce-state true"
)
DOCKER = r"""#!/bin/bash
set -eu
case "$*" in
    'compose ps -q --all backrest') echo "$OWNER" ;;
    'compose ps -q --all quiesce') echo "$GUARD" ;;
    'inspect -f {{index .Config.Labels "com.docker.compose.project"}} '"$OWNER") echo lab ;;
    'inspect -f {{.State.Status}} '*"$OWNER") echo "$OWNER_META" ;;
    'inspect -f {{.State.Status}} '*"$GUARD") echo "$GUARD_META" ;;
    'inspect -f {{range .Mounts}}'*"$OWNER") echo "$OWNER_MOUNTS" ;;
    'inspect -f {{range .Mounts}}'*"$GUARD") echo "$GUARD_MOUNTS" ;;
    "cp $GUARD:/quiesce -") tar -cf - -C "$HOME" daemon; exit "${COPY_CODE:-0}" ;;
    "cp $OWNER:/opt/quiesce/quiesce -") tar -cf - -C "$HOME" mounted ;;
    "exec $GUARD /quiesce status --socket /run/quiesce/control.sock --json")
        echo "$STATUS"; exit "${STATUS_CODE:-0}" ;;
    "exec $OWNER ls -A /var/lib/backup-hooks")
        printf '%s' "${TICKETS-}"; exit "${TICKET_CODE:-0}" ;;
    "top $OWNER -eo pid,comm") echo "$PROCESSES"; exit "${TOP_CODE:-0}" ;;
    "exec $OWNER curl -q --noproxy * -sS --max-time 10 -o /dev/null -w %{http_code} -H Content-Type: application/json --data {} http://127.0.0.1:9898/v1.Backrest/GetConfig")
        [[ ${AUTH:-} == yes ]] || exit 1
        if IFS= read -r line; then exit 1; fi
        printf '%s' "${ANONYMOUS_STATUS-401}"
        exit "${ANONYMOUS_CODE:-0}" ;;
    "exec -i $OWNER curl -q --noproxy * -fsS --max-time 20 --header @- -H Content-Type: application/json --data "'{"selector":{}}'" http://127.0.0.1:9898/v1.Backrest/GetOperations")
        header=
        IFS= read -r header || true
        if [[ ${AUTH:-} == yes ]]; then
            [[ $header == "Authorization: Basic cHJpdmF0ZS12YWx1ZQ==" ]] || exit 22
        else
            [[ -z $header ]] || exit 22
        fi
        printf '%s' '{"operations":[]}'
        exit "${API_CODE:-0}" ;;
    *) echo "$*" >> "$HOME/unexpected"; exit 2 ;;
esac
"""


@unittest.skipUnless(sys.platform == "linux", "simulates the Linux Docker host")
class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.stack = self.home / "backrest"
        self.client = self.stack / "bin/quiesce"
        self.client.parent.mkdir(parents=True)
        for binary in (self.client, self.home / "mounted", self.home / "daemon"):
            binary.write_bytes(b"test-binary\x00")
            binary.chmod(0o755)
        # Only the read-only Docker stub and known local tools are on PATH.
        for tool in ("flock", "grep", "sha256sum", "tar", "wc", "date"):
            (self.home / tool).symlink_to(shutil.which(tool))
        docker = self.home / "docker"
        docker.write_text(DOCKER)
        docker.chmod(0o700)
        self.env = dict(
            HOME=str(self.home),
            PATH=str(self.home),
            OWNER=OWNER,
            GUARD=GUARD,
            OWNER_META=f"running healthy example/backrest:v1.2.3 lab backrest /backrest {self.stack}",
            GUARD_META=f"running healthy example/quiesce:0.2.0 lab quiesce /quiesce {self.stack}",
            OWNER_MOUNTS=OWNER_MOUNTS,
            GUARD_MOUNTS=GUARD_MOUNTS,
            STATUS='{"phase":"idle"}',
            PROCESSES="PID COMMAND\n10 backrest",
        )

    def check(self, *, ok=False, header="", **env):
        args = ["/bin/bash", "-c", SCRIPT.read_text(), "preflight"]
        if header:
            args.append("--require-auth")
        result = subprocess.run(
            args,
            cwd=self.stack,
            env=self.env | env,
            input=header,
            capture_output=True,
            text=True,
            timeout=10,
        )
        unexpected = self.home / "unexpected"
        if unexpected.exists():
            self.fail(f"Unexpected Docker call: {unexpected.read_text()}")
        self.assertEqual(result.returncode == 0, ok, result)
        for private in (
            "test-binary",
            "private-value",
            "cHJpdmF0ZS12YWx1ZQ==",
            OWNER,
            GUARD,
        ):
            self.assertNotIn(private, result.stdout + result.stderr)
        return result

    def test_idle_pair_is_read_only(self):
        before = self.client.stat()
        output = self.check(ok=True).stdout
        self.assertIn("backrest v1.2.3 healthy", output)
        self.assertIn("quiesce 0.2.0 healthy", output)
        self.assertRegex(output, r'\x00{"operations":\[\]}\x00[0-9]+\x00\Z')
        self.assertEqual(self.client.stat().st_ino, before.st_ino)
        self.assertEqual(self.client.stat().st_ctime_ns, before.st_ctime_ns)
        self.assertEqual(set(self.stack.rglob("*")), {self.client.parent, self.client})

    def test_api_receives_header_over_stdin_and_rejects_bad_auth(self):
        header = "Authorization: Basic cHJpdmF0ZS12YWx1ZQ==\n"
        result = self.check(ok=True, header=header, AUTH="yes")
        self.assertRegex(result.stdout, r'\x00{"operations":\[\]}\x00[0-9]+\x00\Z')
        for value in ("", "Authorization: Basic wrong\n"):
            result = self.check(header=value, AUTH="yes")
            self.assertEqual(result.returncode, 22)
            self.assertEqual(result.stdout.count("\x00"), 1)
            self.assertEqual(
                "Check the Backrest admin password" in result.stderr, bool(value)
            )
        result = self.check(header=header, AUTH="yes", API_CODE="22")
        self.assertIn(
            "Backrest preflight: Cannot read the operation queue", result.stderr
        )
        self.assertEqual(result.stdout.count("\x00"), 1)

    def test_require_auth_stops_before_querying_queue_without_anonymous_401(self):
        header = "Authorization: Basic cHJpdmF0ZS12YWx1ZQ==\n"
        for status in ("", "200", "302", "403", "500", "401private-value"):
            with self.subTest(status=status):
                result = self.check(header=header, AUTH="yes", ANONYMOUS_STATUS=status)
                self.assertIn("Expected HTTP 401", result.stderr)
                self.assertNotIn("\x00", result.stdout)
        result = self.check(header=header, AUTH="yes", ANONYMOUS_CODE="1")
        self.assertIn("Cannot verify Backrest authentication", result.stderr)
        self.assertNotIn("\x00", result.stdout)

    def test_rejects_a_concurrent_upgrade(self):
        lock = os.open(self.stack, os.O_RDONLY)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertIn("upgrade", self.check().stderr)

    def test_missing_replaced_and_unhealthy_containers(self):
        owner, guard = self.env["OWNER_META"], self.env["GUARD_META"]
        for key, value in (
            ("OWNER", ""),
            ("OWNER", OWNER + "\n" + GUARD),
            ("GUARD", GUARD[:12]),
            ("GUARD", OWNER),
            ("OWNER_META", owner.replace("running", "exited")),
            ("OWNER_META", owner.replace("v1.2.3", "private-value/invalid")),
            ("GUARD_META", guard.replace("healthy", "unhealthy")),
            ("GUARD_META", guard.replace(" lab ", " other ")),
            ("OWNER_META", owner.replace(" lab backrest ", " lab other ")),
            ("OWNER_META", owner.replace(" /backrest ", " /other ")),
            ("GUARD_META", guard.replace(" /quiesce ", " /other ")),
            ("GUARD_META", guard.replace(str(self.stack), "/other")),
        ):
            with self.subTest(key=key, value=value):
                self.check(**{key: value})

    def test_original_control_state_and_ticket_volumes_are_required(self):
        for key, mounts in (
            ("OWNER_MOUNTS", OWNER_MOUNTS),
            ("GUARD_MOUNTS", GUARD_MOUNTS),
        ):
            for value in (
                mounts.replace("volume", "bind"),
                mounts.replace("lab_quiesce-control", "other_quiesce-control"),
                mounts.replace("true", "false"),
                mounts.replace("false", "true"),
                mounts.splitlines()[0],
                mounts.splitlines()[1],
            ):
                if value != mounts:
                    with self.subTest(key=key, value=value):
                        self.check(**{key: value})

    def test_unequal_binaries_and_failed_copy_even_after_complete_archive(self):
        self.check(COPY_CODE="1")
        for binary in (self.client, self.home / "mounted", self.home / "daemon"):
            with self.subTest(binary=binary):
                original = binary.read_bytes()
                binary.write_bytes(b"private-value")
                self.check()
                binary.write_bytes(original)

    def test_missing_nonexecutable_or_linked_client(self):
        directory = self.client.parent
        real = directory.rename(self.home / "actual-bin")
        directory.symlink_to(real)
        self.check()
        directory.unlink()
        real.rename(directory)
        self.client.chmod(0o600)
        self.check()
        self.client.unlink()
        self.check()
        self.client.symlink_to(self.home / "mounted")
        self.check()

    def test_status_tickets_and_processes_must_be_readable_and_idle(self):
        for env in (
            {"STATUS": ""},
            {"STATUS": '{"phase":"resuming","error":"private-value"}'},
            {"STATUS": '{"phase":"idle","other":true}'},
            {"STATUS_CODE": "1"},
            {"TICKETS": ".private-value\n"},
            {"TICKET_CODE": "1"},
            {"PROCESSES": "PID COMMAND"},
            {"PROCESSES": "10 backrest\n11 restic"},
            {"PROCESSES": "10 backrest\n11 quiesce"},
            {"TOP_CODE": "1"},
            {"API_CODE": "1"},
        ):
            with self.subTest(env=env):
                self.check(**env)
