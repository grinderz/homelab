"""Use one password-store entry for the seed hash and local Backrest API."""

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path


def credentials(entry):
    if (
        not isinstance(entry, str)
        or not re.fullmatch(r"[\w][\w.:@/-]*", entry)
        or ".." in entry.split("/")
    ):
        raise SystemExit("Set backrest_seed.admin_entry to a password-store entry")
    env = os.environ.copy()
    reader = shutil.which("passp")
    if not reader:
        reader = shutil.which("pass")
        if not reader:
            raise SystemExit("Install passp or pass to read the Backrest account")
        # Match the chezmoi template. Only plain pass needs the fallback store.
        if not env.get("PASSWORD_STORE_DIR"):
            env["PASSWORD_STORE_DIR"] = str(Path.home() / "sync/pass")
    result = subprocess.run([reader, "show", entry], capture_output=True, env=env)
    if not result.returncode:
        lines = result.stdout.splitlines()
        hashes = [
            line.partition(b":")[2].strip()
            for line in lines
            if line.startswith(b"passwordBcrypt:")
        ]
        if (
            lines
            and 1 <= len(lines[0]) <= 72
            and b"login: admin" in lines[1:]
            and len(hashes) == 1
        ):
            try:
                digest = base64.b64decode(hashes[0], validate=True)
            except ValueError:
                digest = b""
            if re.fullmatch(
                rb"\$2[aby]\$(0[4-9]|[12]\d|3[01])\$[./A-Za-z0-9]{53}", digest
            ):
                return lines[0], hashes[0].decode("ascii")
    raise SystemExit(
        "Check the Backrest admin password, login and passwordBcrypt in passp"
    )


def seed_auth(seed):
    if "admin_entry" not in seed:
        return {"disabled": True}
    _, digest = credentials(seed["admin_entry"])
    return {"disabled": False, "users": [{"name": "admin", "passwordBcrypt": digest}]}


def curl_header():
    # Only the entry name travels through the environment. The header goes to
    # curl over SSH stdin, never through a command argument or a remote file.
    entry = os.environ.get("BACKREST_ADMIN_ENTRY")
    if not entry:
        return ""
    password, _ = credentials(entry)
    value = base64.b64encode(b"admin:" + password).decode("ascii")
    return f"Authorization: Basic {value}\n"
