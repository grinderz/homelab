"""Render synthetic Miniflux secrets and check Compose without a Docker daemon."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
SOURCE = STACK.parent / "chezmoi"
DB_SECRET = r""" $NAME ${UNSET} # @/?%= \'" \n "quoted" """
ADMIN_SECRET = """a # $OTHER "admin" 'test'""" + "\\"


class EnvTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        bin_dir = self.root / ".local/bin"
        bin_dir.mkdir(parents=True)
        for name in ("passp", "pass"):
            command = bin_dir / name
            command.write_text(
                "#!/bin/sh\n"
                'test "$1" = show && test "$2" = db || exit 1\n'
                "printf '%s\\nmetadata\\n' \"$DB_SECRET\"\n"
            )
            command.chmod(0o700)
        self.env = {
            "HOME": str(self.root),
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "DOCKER_HOST": f"unix://{self.root}/no-docker",
            "DB_SECRET": DB_SECRET,
        }

    def run_tool(self, *args, **kwargs):
        return subprocess.check_output(
            args, cwd=self.root, env=self.env, text=True, **kwargs
        )

    def render(self):
        values = {
            "DATA_DIR": "/srv/db",
            "DUMP_DIR": "/srv/dumps",
            "DB_PASSWORD": "{{passp:db}}",
            "ADMIN_PASSWORD": ADMIN_SECRET,
        }
        return self.run_tool(
            "chezmoi",
            "--config",
            "/dev/null",
            "--config-format",
            "toml",
            "--source",
            str(SOURCE),
            "--destination",
            str(self.root),
            "--override-data",
            json.dumps({"homelab": {"miniflux": values}}),
            "execute-template",
            input=(SOURCE / "miniflux/private_dot_env.tmpl").read_text(),
        )

    def test_password_quoting(self):
        lines = self.render().splitlines()
        for key, value in (
            ("DB_PASSWORD", DB_SECRET),
            ("ADMIN_PASSWORD", ADMIN_SECRET),
        ):
            self.assertIn(f"{key}=" + json.dumps(value).replace("$", "$$"), lines)

    def test_compose_passwords(self):
        # A temporary HOME hides user-installed CLI plugins on macOS.
        if shutil.which("docker-compose"):
            compose = ("docker-compose",)
        elif (
            shutil.which("docker")
            and not subprocess.run(
                ["docker", "compose", "version"], env=self.env, capture_output=True
            ).returncode
        ):
            compose = ("docker", "compose")
        else:
            self.skipTest("Docker Compose is not installed")
        shutil.copyfile(STACK / "compose.yaml", self.root / "compose.yaml")
        config = (*compose, "config")
        for text, db, admin in (
            (self.render(), DB_SECRET, ADMIN_SECRET),
            (
                (STACK / ".env.example")
                .read_text()
                .replace("DB_PASSWORD=", "DB_PASSWORD=manual"),
                "manual",
                "",
            ),
        ):
            (self.root / ".env").write_text(text)
            model = json.loads(self.run_tool(*config, "--format", "json"))
            services = model["services"]
            app = services["miniflux"]["environment"]
            self.assertEqual(
                app["DATABASE_URL"], "postgres://miniflux@db/miniflux?sslmode=disable"
            )
            # Compose doubles literal dollars when serializing the resolved model.
            self.assertEqual(app["ADMIN_PASSWORD"], admin.replace("$", "$$"))
            self.assertEqual(app["PGPASSWORD"], db.replace("$", "$$"))
            self.assertEqual(
                services["db"]["environment"]["POSTGRES_PASSWORD"], app["PGPASSWORD"]
            )
            self.assertEqual(
                services["db-dump"]["environment"]["PGPASSWORD"], app["PGPASSWORD"]
            )
