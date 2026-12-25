"""Exercise the workstation SSH interface without a network or Docker daemon."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SSH = """#!/bin/sh
set -eu
[ "$1" = -F ] && [ "$2" -ef "$HOME/ssh config" ] || exit 2
shift 2
if [ "$1" = -t ]; then echo tty; shift; fi
[ "$1" = stub ]
shift
if [ "$#" = 0 ]; then echo shell; exit; fi
if [ "$1" = rsync ] && [ "$2" = --server ]; then exec "$@"; fi
[ "$#" = 1 ]
exec sh -c "$1"
"""


class RemoteTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.home / "repo"
        self.remote = self.home / "remote  checkout"
        (self.remote / "app").mkdir(parents=True)
        (self.repo / "app").mkdir(parents=True)
        (self.repo / "app/compose.yaml").touch()
        shutil.copytree(ROOT / "scripts", self.repo / "scripts")
        shutil.copyfile(ROOT / "Makefile", self.repo / "Makefile")
        (self.repo / "local.mk").write_text(
            'DEPLOY_SSH := ssh -F "$(HOME)/ssh config"\n'
            "DEPLOY_HOST := stub\n"
            "DEPLOY_PATH := $(HOME)/remote  checkout\n"
        )
        (self.home / "ssh config").touch()
        (self.home / "ssh").write_text(SSH)
        (self.home / "ssh").chmod(0o700)

    def make(self, target, args="", *options, ok=True):
        result = subprocess.run(
            ["make", "-s", target, f"ARGS={args}", *options],
            cwd=self.repo,
            env=dict(
                HOME=str(self.home),
                PATH=f"{self.home}:{os.environ['PATH']}",
                RSYNC_RSH="false",
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout.splitlines()

    def test_shell_and_networks_do_not_request_a_tty(self):
        (self.remote / "networks.sh").write_text("echo networks\n")
        with (self.repo / "local.mk").open("a") as settings:
            settings.write("DEPLOY_SSH := ssh -F ~/ssh\\ config\n")
        self.assertEqual(self.make("shell"), ["shell"])
        self.assertEqual(self.make("networks"), ["networks"])

    def test_standalone_host_cannot_be_an_ssh_option(self):
        (self.home / "ssh").write_text("#!/bin/sh\necho contacted\n")
        self.assertEqual(self.make("shell", "", "DEPLOY_HOST=-V", ok=False), [])

    @unittest.skipUnless(shutil.which("rsync"), "requires rsync")
    def test_preflight_and_rsync_use_identical_ssh_options(self):
        shutil.copyfile(ROOT / "deploy-root.sh", self.repo / "deploy-root.sh")
        (self.remote / ".homelab-deploy").write_text("homelab-v1\n")
        # Backslash-escaped spaces are parsed differently by rsync and sh.
        with (self.repo / "local.mk").open("a") as settings:
            settings.write("DEPLOY_SSH := ssh -F $(HOME)/ssh\\ config\n")
        self.make("deploy.diff")

    @unittest.skipUnless(shutil.which("rsync"), "requires rsync")
    def test_pull_resolves_the_ssh_profile_from_the_checkout(self):
        shutil.copyfile(ROOT / "deploy-root.sh", self.repo / "deploy-root.sh")
        (self.remote / "app/.env").write_text("live")
        destination = self.home / "state/pulled"
        self.make(
            "secrets.pull",
            "",
            'DEPLOY_SSH=ssh -F "../ssh config"',
            f"PULL_DIR={destination}",
        )
        self.assertEqual((destination / "app/.env").read_text(), "live")

    def test_backrest_start_uses_the_deployed_script(self):
        script = self.remote / "backrest/scripts/up.sh"
        script.parent.mkdir(parents=True)
        script.write_text('echo "$1"\n')
        self.assertEqual(self.make("up.backrest", "--wait"), ["--wait"])

    def test_backup_preflight_uses_workstation_module_without_bypass(self):
        module = self.repo / "scripts/backup_preflight.py"
        module.write_text("def check(remote): print(remote.host, remote.root)\n")
        config = self.home / "chezmoi.toml"
        config.write_text(
            '[data.hosts.nas]\ndeploy_host = "stub"\n'
            'deploy_path = "/srv/lab"\nkomodo_stacks = ["backrest"]\n'
        )
        self.assertEqual(self.make("backup.preflight"), [f"stub {self.remote}"])
        self.assertEqual(
            self.make("backup.preflight", "", "HOST=nas", f"HOMELAB_CONFIG={config}"),
            ["stub /srv/lab"],
        )

    def test_backup_preflight_rejects_args_and_stack_before_ssh(self):
        (self.home / "ssh").write_text("#!/bin/sh\necho contacted\n")
        for args in (("--force",), ("", "STACK=app")):
            self.assertEqual(self.make("backup.preflight", *args, ok=False), [])

    def test_logs_forward_arguments_and_failed_pull_stops_update(self):
        docker = self.home / "docker"
        docker.write_text(
            '#!/bin/sh\n[ "$PWD" = "$HOME/remote  checkout/app" ] || exit 2\n'
            'echo "$*"\n[ "$*" != "compose pull" ]\n'
        )
        docker.chmod(0o700)
        self.assertEqual(
            self.make("logs.app", "--since 5m"),
            ["tty", "compose logs -f --tail=200 --since 5m"],
        )
        self.assertEqual(
            self.make("update.app", "--ignored", ok=False), ["tty", "compose pull"]
        )

    def test_backup_configure_receives_ssh_argv_and_deploy_path(self):
        configure = self.repo / "backrest/scripts/configure.py"
        configure.parent.mkdir(parents=True)
        configure.write_text(
            'import os, sys\nprint(*sys.argv[1:], os.environ["DEPLOY_PATH"], sep="\\n")\n'
        )
        self.assertEqual(
            self.make("backup.configure"),
            ["ssh", "-F", str(self.home / "ssh config"), "stub", str(self.remote)],
        )
