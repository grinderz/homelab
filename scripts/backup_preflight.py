"""Check Backrest on the Docker host. Keep operation details off the terminal."""

import json
import re
import shlex
import subprocess
from pathlib import Path

from backrest_auth import curl_header

WINDOW_MS = 30 * 60 * 1000
FINISHED = {
    "STATUS_SUCCESS",
    "STATUS_ERROR",
    "STATUS_WARNING",
    "STATUS_SYSTEM_CANCELLED",
    "STATUS_USER_CANCELLED",
}

SUMMARY = re.compile(rb"backrest [\w.-]+ healthy\nquiesce [\w.-]+ healthy\n")


def millis(value):
    if type(value) not in (int, str) or not re.fullmatch(
        r"[1-9][0-9]{0,18}", str(value)
    ):
        raise ValueError
    result = int(value)
    if result > 2**63 - 1:
        raise ValueError
    return result


def check_queue(raw, clock):
    try:
        if not re.fullmatch(rb"[1-9][0-9]{12}", clock):
            raise ValueError
        now = millis(clock.decode("ascii"))
        data = json.loads(raw)
        operations = data["operations"]
        if not isinstance(operations, list):
            raise ValueError
        pending = []
        active = 0
        for operation in operations:
            status = operation["status"]
            if status == "STATUS_INPROGRESS":
                active += 1
            elif status == "STATUS_PENDING":
                pending.append(millis(operation["unixTimeStartMs"]))
            elif status not in FINISHED:
                raise ValueError
    except KeyError, ValueError, TypeError, RecursionError:
        raise SystemExit(
            "Cannot verify Backrest operation status or start times."
        ) from None
    if active:
        raise SystemExit(
            f"Backrest has {active} active operation(s). Wait before upgrading."
        )
    if not pending:
        return "No active or pending operations.", None
    first = min(pending)
    remaining = first - now
    if remaining < WINDOW_MS:
        raise SystemExit("A Backrest operation is overdue or due in under 30 minutes.")
    return (
        f"No active operations. {len(pending)} pending. "
        f"Next start in {remaining // 60000} minutes.",
        first - WINDOW_MS,
    )


def check(remote):
    root = shlex.quote(remote.root.rstrip("/"))
    # Keep SSH stdin for curl. Only the public probe travels in the command.
    probe = Path(__file__).with_name("backup-preflight.sh").read_text()
    header = curl_header().encode("ascii")
    args = ["bash", "-c", probe, "preflight"]
    if header:
        args.append("--require-auth")
    command = (
        f'root={root}; test ! -L "$root" && test ! -L "$root/backrest" '
        f'&& cd "$root/backrest" && exec {shlex.join(args)}'
    )
    try:
        result = subprocess.run(
            [*remote.ssh, remote.host, command],
            input=header,
            capture_output=True,
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit("Backrest preflight timed out.") from None
    if result.returncode:
        # Only the probe's own diagnostics are safe to display. In particular
        # curl, Docker and SSH errors can contain private paths or responses.
        for line in result.stderr.splitlines():
            if line.startswith(b"Backrest preflight: "):
                raise SystemExit(line.decode("utf-8", "replace"))
        raise SystemExit(
            "Backrest preflight failed. Check SSH, Docker and local API access."
        )
    fields = result.stdout.split(b"\0")
    if len(fields) != 4 or fields[-1] or not SUMMARY.fullmatch(fields[0]):
        raise SystemExit("Incomplete Backrest preflight response.")
    summary, operations, clock, _ = fields
    report, deadline = check_queue(operations, clock)
    print(summary.decode("ascii").strip())
    print("Quiesce client matches the running daemon.")
    print("Quiesce idle. No tickets, restic or Quiesce clients.")
    print(report)
    print("Backrest preflight passed. Recheck if the maintenance window changes.")
    return deadline
