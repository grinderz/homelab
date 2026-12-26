"""Exercise the real entrypoint with disposable data and a stub Backrest."""

import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[1] / "compose.yaml"
ADMIN = {"users": [{"name": "admin", "passwordBcrypt": "synthetic"}]}


class StartupTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for directory in ("seed", "data", "userdata/komodo"):
            (self.root / directory).mkdir(parents=True)
        self.runtime = self.root / "data/config.json"
        self.seed = self.root / "seed/config.json"
        self.seed.write_text(json.dumps({"auth": ADMIN | {"disabled": False}}))
        (self.root / "backrest").write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --validate-config ]; then\n'
            "  echo synthetic-private-diagnostic >&2\n"
            '  exit "$VALIDATE_STATUS"\n'
            "fi\n"
            "echo started\n"
        )
        (self.root / "backrest").chmod(0o700)
        raw = COMPOSE.read_text().split("      - |\n", 1)[1].split("    ports:", 1)[0]
        script = textwrap.dedent(raw).replace("$$", "$")
        for path in ("/data/", "/seed/", "/userdata/", "/backrest"):
            script = script.replace(path, "." + path)
        self.script = script

    def startup(self, *, starts, invalid=False):
        result = subprocess.run(
            ["/bin/sh", "-ec", self.script],
            cwd=self.root,
            env=os.environ | {"VALIDATE_STATUS": str(int(invalid))},
            text=True,
            capture_output=True,
        )
        self.assertNotIn("synthetic-private-diagnostic", result.stderr)
        self.assertEqual(result.returncode == 0, starts, result.stderr)
        self.assertEqual(result.stdout.strip(), "started" if starts else "")
        if not starts:
            self.assertIn("admin login", result.stderr)

    def test_seed_and_recovered_config(self):
        (self.root / "userdata/komodo/agent-keys").mkdir()
        self.startup(starts=True)
        self.assertEqual(self.runtime.read_bytes(), self.seed.read_bytes())
        config = {
            "plans": [{"schedule": {"disabled": True}}],
            "hook": 'echo "disabled":true } ] { \\ "auth"',
            "auth": ADMIN,
        }
        for indent in (None, 2):
            payload = json.dumps(config, indent=indent)
            self.runtime.write_text(payload)
            self.startup(starts=True)
            self.assertEqual(self.runtime.read_text(), payload)
        self.startup(starts=False, invalid=True)

    def test_reject_unsafe_restore_before_start(self):
        (self.root / "userdata/komodo/dumps").mkdir()
        for auth in (
            None,
            {},
            {"disabled": True},
            ADMIN | {"disabled": True},
            {"users": [{"name": "other"}]},
        ):
            config = {"auth": auth, "extra": {"auth": ADMIN}}
            self.runtime.write_text(json.dumps(config))
            with self.subTest(auth=auth):
                self.startup(starts=False)
                self.assertEqual(json.loads(self.runtime.read_text()), config)
        self.runtime.write_text(
            json.dumps({"auth": ADMIN | {"disabled": True}}).replace(
                '"disabled"', r'"d\u0069sabled"'
            )
        )
        self.startup(starts=False)

    def test_unrelated_custom_mount_does_not_require_admin(self):
        (self.root / "userdata/komodo/project-files").mkdir()
        self.runtime.write_text('{"auth":{"disabled":true}}')
        self.startup(starts=True)
