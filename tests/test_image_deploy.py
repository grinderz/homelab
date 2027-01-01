"""Verify helper transfers using real rsync, a fake SSH host and no services."""

import json
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
fixtures = runpy.run_path(str(ROOT / "backrest/tests/test_deploy.py"))
HELPER = "scripts/komodo-image.sh"
STACKS = ("notify", "cloud-sync", "gatus", "beszel", "miniflux", "rtorrent")


class ImageTransferTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = fixtures["deployment_env"](self.home)
        self.repo = self.home / "repo"
        self.remote = self.home / "remote"
        self.repo.mkdir()
        self.remote.mkdir()
        fixtures["copy_deploy_files"](self.repo)
        self.source = self.repo / HELPER
        self.source.write_text("shared")
        self.marker = self.remote / fixtures["MARKER"]
        self.marker.write_bytes(fixtures["MARKER_DATA"])
        for name in STACKS:
            for base in (self.repo, self.remote):
                (base / name).mkdir()
                (base / name / "compose.yaml").write_text("services: {}\n")
        self.config = Path(self.env["XDG_CONFIG_HOME"]) / "homelab/source/chezmoi.toml"
        self.config.parent.mkdir(parents=True)
        self.select("notify", "cloud-sync")

    def select(self, *names):
        self.config.write_text(
            f"""
[data.hosts.nas]
deploy_host = "stub"
deploy_path = {json.dumps(str(self.remote))}
komodo_stacks = {json.dumps(STACKS)}
komodo_images = {{ repo = "example/homelab", stacks = {json.dumps(names)} }}
komodo = {{ DATA_DIR = "/srv/komodo" }}
notify = {{ PORT = 8000 }}
gatus = {{ PORT = 8083 }}
beszel = {{ DATA_DIR = "/srv/beszel" }}
miniflux = {{ DATA_DIR = "/srv/miniflux", DUMP_DIR = "/srv/dumps" }}
rtorrent = {{ STATE_DIR = "/srv/rtorrent" }}
cloud_sync = {{ DATA_DIR = "/srv/mirrors" }}
"""
        )

    def make(self, target, *args, ok=True, host=True):
        command = ["make", target]
        if host:
            command.append("HOST=nas")
        else:
            command.extend(["DEPLOY_HOST=stub", f"DEPLOY_PATH={self.remote}"])
        result = subprocess.run(
            [*command, *args],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_only_selected_helpers_change(self):
        old = self.remote / "cloud-sync" / HELPER
        old.parent.mkdir()
        old.write_text("staler")
        shutil.copystat(self.source, old)
        for name in ("scripts/sync.sh", "compose.yaml", ".env"):
            (self.remote / "cloud-sync" / name).write_text("live")
        (self.repo / "cloud-sync/scripts").mkdir()
        (self.repo / "cloud-sync/scripts/sync.sh").write_text("unreviewed")
        new = self.remote / "notify" / HELPER
        self.assertIn(HELPER, self.make("deploy.images.diff"))
        self.assertFalse(new.parent.exists())
        self.assertEqual(old.read_text(), "staler")
        self.make("deploy.images")
        self.assertEqual(old.read_text(), "shared")
        self.assertEqual(new.read_text(), "shared")
        self.assertFalse((self.remote / "gatus/scripts").exists())
        for name in ("scripts/sync.sh", "compose.yaml", ".env"):
            self.assertEqual((self.remote / "cloud-sync" / name).read_text(), "live")
        self.assertNotIn(HELPER, self.make("deploy.images.diff"))

    def test_full_and_scoped_deploy_protect_installed_helpers_only(self):
        self.select(*STACKS)
        # The running rTorrent container already mounts this directory.
        entrypoint = Path("rtorrent/scripts/entrypoint.sh")
        for base in (self.repo, self.remote):
            (base / entrypoint).parent.mkdir()
        shutil.copyfile(ROOT / entrypoint, self.repo / entrypoint)
        (self.remote / entrypoint).write_text("live")
        self.make("deploy.images")
        self.assertEqual((self.remote / entrypoint).read_text(), "live")
        # Mirror the checkout layout so the preview can distinguish the
        # protected helper from other host-only files in scripts/.
        for project in ("gatus", "notify", "beszel"):
            directory = self.repo / project / "scripts"
            directory.mkdir()
            shutil.copyfile(
                ROOT / project / "scripts/.gitignore", directory / ".gitignore"
            )
        (self.repo / "miniflux/scripts").mkdir()
        shutil.copyfile(
            ROOT / "miniflux/scripts/dump.sh", self.repo / "miniflux/scripts/dump.sh"
        )
        # A local duplicate must not bypass the separate reviewed transfer.
        local = self.repo / "cloud-sync" / HELPER
        local.parent.mkdir()
        local.write_text("duplicate")
        for stack in (*STACKS, None):
            with self.subTest(stack=stack):
                directory = self.remote / (stack or "notify") / "scripts"
                stale = directory / "stale.sh"
                stale.write_text("obsolete")
                args = [f"STACK={stack}"] if stack else []
                for target in ("deploy.diff", "deploy"):
                    output = self.make(target, *args)
                    self.assertNotIn("cannot delete non-empty directory", output)
                    self.assertNotIn(HELPER, output)
                    if target == "deploy.diff":
                        self.assertIn("host only (kept)", output)
                        self.assertIn("scripts/stale.sh", output)
                self.assertEqual(stale.read_text(), "obsolete")
                if stack in ("rtorrent", None):
                    self.assertEqual(
                        (self.remote / entrypoint).read_bytes(),
                        (self.repo / entrypoint).read_bytes(),
                    )
                for name in STACKS:
                    self.assertEqual(
                        (self.remote / name / HELPER).read_text(), "shared"
                    )

    def test_explicit_host_selection_and_existing_marker_required(self):
        for goal in ("deploy.images.diff", "deploy.images"):
            self.assertIn("HOST", self.make(goal, host=False, ok=False))
            for extra in ("STACK=notify", "ARGS=--delete"):
                self.assertIn("HOST", self.make(goal, extra, ok=False))
        self.marker.unlink()
        self.make("deploy.images", ok=False)
        self.assertFalse(self.marker.exists())
        self.marker.write_text("invalid")
        self.make("deploy.images", ok=False)
        self.config.write_text(
            "\n".join(
                line
                for line in self.config.read_text().splitlines()
                if not line.startswith("komodo_images")
            )
        )
        self.assertIn("komodo_images", self.make("deploy.images", ok=False))
        self.assertFalse((self.remote / "notify/scripts").exists())

    def test_all_destinations_checked_before_first_write(self):
        stack = self.remote / "cloud-sync"
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "compose.yaml").write_text("services: {}\n")
        (stack / "scripts").mkdir()
        for path in (stack, stack / "scripts", stack / HELPER):
            with self.subTest(path=path):
                backup = self.home / "original"
                if path.exists():
                    path.rename(backup)
                path.symlink_to(
                    outside if path != stack / HELPER else outside / "missing"
                )
                self.make("deploy.images", ok=False)
                self.assertFalse((self.remote / "notify/scripts").exists())
                self.assertEqual([p.name for p in outside.iterdir()], ["compose.yaml"])
                path.unlink()
                if backup.exists():
                    backup.rename(path)

    def test_reject_linked_local_source(self):
        original = self.home / "original"
        self.source.rename(original)
        self.source.symlink_to(original)
        self.make("deploy.images", ok=False)
        self.assertFalse((self.remote / "notify/scripts").exists())

    def test_deploy_cannot_redirect_installed_helper_via_local_directory_link(self):
        self.make("deploy.images")
        (self.repo / "notify/scripts").symlink_to(self.home)
        for args in ([], ["STACK=notify"]):
            self.make("deploy", *args, ok=False)
            self.assertEqual((self.remote / "notify" / HELPER).read_text(), "shared")
