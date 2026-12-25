"""Exercise deployment with local rsync and disposable directories."""

import fcntl
import os
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MARKER = ".homelab-deploy"
MARKER_DATA = b"homelab-v1\n"


def copy_deploy_files(dst):
    for name in ("Makefile", "deploy-root.sh", "secrets-chown.sh"):
        shutil.copyfile(ROOT / name, dst / name)
    shutil.copytree(ROOT / "scripts", dst / "scripts", dirs_exist_ok=True)


def deployment_env(home, *, deny_rsync=False):
    chown = home / "chown"
    chown.write_text(
        '#!/bin/sh\necho "$*" >> "$HOME/chowns"\n[ "${CHOWN_CASE:-}" != failure ]\n'
    )
    chown.chmod(0o700)
    if deny_rsync:
        # Even a failed guard must never let a test touch the real root.
        stub = home / "rsync"
        stub.write_text('#!/bin/sh\ntouch "$HOME/transferred"\nexit 2\n')
        stub.chmod(0o700)
    ssh = home / "ssh"
    # SSH joins the command for the remote shell. Keep that parsing step so a
    # split path is visible in previews. Only allow writes with protected args.
    ssh.write_text(
        """#!/bin/sh
set -eu
[ "$1" = stub ]
shift
case "$1" in
    *'cd "'*)
        case "${CHOWN_CASE:-}" in
            empty) exec </dev/null ;;
            prefix) head -n 1 | sh -c "$*"; exit ;;
            no_footer) sed '$d' | sh -c "$*"; exit ;;
            wrong_footer) sed '$s/secrets-chown/deploy-root/' | sh -c "$*"; exit ;;
            crlf) awk '{printf "%s\\r\\n", $0}' | sh -c "$*"; exit ;;
            after_footer) { cat; echo :; } | sh -c "$*"; exit ;;
            disconnect) exit 255 ;;
        esac ;;
    "set -eu"*) ;;
    rsync)
        [ "$2" = --server ]
        flags=$3
        [ "$flags" != --sender ] || flags=$4
        # Ignore protocol capabilities after the dot when checking -s or -n.
        case "${flags%%.*}" in -*[sn]*) ;; *) exit 2 ;; esac ;;
    *) exit 2 ;;
esac
exec sh -c "$*"
"""
    )
    ssh.chmod(0o700)
    return dict(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / "xdg"),
        PATH=str(home) + os.pathsep + os.environ["PATH"],
        RSYNC_OLD_ARGS="1",  # Match clients before 3.2.4.
    )


def run_deploy(src, env, remote, target, *args):
    return subprocess.run(
        ["make", target, "DEPLOY_HOST=stub", f"DEPLOY_PATH={remote}", *args],
        cwd=src,
        env=env,
        capture_output=True,
        text=True,
    )


class DeploymentGuardTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = deployment_env(self.home, deny_rsync=True)
        copy_deploy_files(self.home)
        (self.home / "app").mkdir()
        (self.home / "app/compose.yaml").touch()

    def reject(self, path, *args, target="deploy.diff", error="DEPLOY_PATH"):
        result = run_deploy(self.home, self.env, path, target, *args)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(error, result.stdout + result.stderr)
        self.assertFalse((self.home / "transferred").exists())

    def reject_deployment(self, path):
        for target, args in product(("deploy", "deploy.diff"), ((), ("STACK=app",))):
            with self.subTest(target=target, args=args):
                self.reject(path, *args, target=target)

    def test_unmarked_data_is_never_adopted_or_deleted(self):
        for name in ("app/db/PG_VERSION", ".hidden"):
            with self.subTest(name=name):
                remote = self.home / f"remote-{Path(name).name}"
                data = remote / name
                data.parent.mkdir(parents=True)
                data.write_text("keep")
                self.reject_deployment(remote)
                self.reject(remote, target="deploy.init")
                self.assertFalse((remote / MARKER).exists())
                self.assertEqual(data.read_text(), "keep")

    def test_incomplete_ssh_input_cannot_skip_the_check(self):
        ssh = self.home / "ssh"
        original = ssh.read_text()
        for transfer, error in (
            ("exec </dev/null\nexec sh", "Missing deploy-root.sh"),
            ("head -n 1 | sh", "Incomplete deploy-root.sh"),
        ):
            ssh.write_text(original.replace("exec sh", transfer))
            for target in ("deploy.diff", "deploy", "deploy.init"):
                with self.subTest(transfer=transfer, target=target):
                    self.reject(self.home, target=target, error=error)

    def test_truncated_local_script_is_rejected_before_execution(self):
        script = self.home / "deploy-root.sh"
        script.write_text('touch "$HOME/executed"\n')
        for target in ("deploy.diff", "deploy", "deploy.init"):
            with self.subTest(target=target):
                self.reject(
                    self.home,
                    "STACK=app",
                    target=target,
                    error="Incomplete deploy-root.sh",
                )
                self.assertFalse((self.home / "executed").exists())

    def test_init_requires_an_existing_deployment(self):
        remote = self.home / "typo"
        self.reject(remote, target="deploy.init")
        self.assertFalse(remote.exists())
        remote.mkdir()
        self.reject(remote, target="deploy.init")
        self.assertEqual(list(remote.iterdir()), [])

    def check_legacy_init(self, remote):
        self.reject_deployment(remote)
        self.assertFalse((remote / MARKER).exists())
        for _ in range(2):
            result = run_deploy(self.home, self.env, remote, "deploy.init")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((remote / MARKER).read_bytes(), MARKER_DATA)
            self.assertFalse((self.home / "transferred").exists())

    def test_init_requires_a_recognizable_legacy_deployment(self):
        remote = self.home / "legacy host"
        remote.mkdir()
        for name in ("Makefile", "networks.sh"):
            (remote / name).write_text("legacy")
        (remote / ".github").mkdir()
        (remote / "app").mkdir()
        (remote / "app/compose.yaml").write_text("legacy")
        (remote / "app/.env.example").write_text("example")
        script = remote / "secrets-chown.sh"
        script.symlink_to("networks.sh")
        self.reject(remote, target="deploy.init")
        script.unlink()
        script.touch()
        self.reject(remote, target="deploy.init")
        script.write_text("legacy")
        (remote / "other").mkdir()
        self.reject(remote, target="deploy.init")
        (remote / "other").rmdir()
        self.check_legacy_init(remote)

    def test_init_after_stack_only_deploy_checks_the_whole_root(self):
        remote = self.home / "legacy"
        (remote / "app").mkdir(parents=True)
        (remote / "app/compose.yaml").write_text("legacy")
        self.reject(remote, target="deploy.init")
        (remote / "app/.env.example").write_text("example")
        (remote / ".hidden").touch()
        self.reject(remote, target="deploy.init")
        (remote / ".hidden").unlink()
        (remote / "app").rename(remote / "other")
        self.reject(remote, target="deploy.init")
        (remote / "other").rename(remote / "app")
        self.check_legacy_init(remote)

    def test_settings_transfer_rejects_an_invalid_marker(self):
        remote = self.home / "remote"
        remote.mkdir()
        (remote / MARKER).write_text("wrong deployment")
        (self.home / "app/.env").write_text("TEST=1")
        for target in ("secrets.push", "secrets.pull"):
            with self.subTest(target=target):
                self.reject(
                    remote,
                    "STACK=app",
                    "SECRETS_SOURCE=.",
                    f"PULL_DIR={self.home / 'pulled'}",
                    target=target,
                    error="Invalid deployment marker",
                )

    def test_root_and_marker_must_be_real_and_valid(self):
        remote = self.home / "remote"
        remote.mkdir()
        marker = remote / MARKER
        marker.write_bytes(MARKER_DATA)
        link = self.home / "link"
        link.symlink_to(remote)
        self.reject_deployment(f"{link}/")
        self.reject(link, target="deploy.init")
        marker.rename(self.home / "external")
        marker.symlink_to(self.home / "external")
        self.reject_deployment(remote)
        self.reject(remote, target="deploy.init")
        self.assertTrue(marker.is_symlink())
        marker.unlink()
        for invalid in (MARKER_DATA + b"bad\n", MARKER_DATA + b"\n", MARKER_DATA[:-1]):
            with self.subTest(invalid=invalid):
                marker.write_bytes(invalid)
                self.reject_deployment(remote)
                self.reject(remote, target="deploy.init")
                self.assertEqual(marker.read_bytes(), invalid)

    def test_minimum_make_version(self):
        for version in ("3.81", "4.3", "4.4", "4.4.0"):
            with self.subTest(version=version):
                self.reject(
                    self.home, "-n", f"MAKE_VERSION={version}", error="GNU Make 4.4.1"
                )
        for version in ("4.4.1", "4.10", "5.0"):
            with self.subTest(version=version):
                result = run_deploy(
                    self.home,
                    self.env,
                    self.home,
                    "stacks",
                    "-n",
                    f"MAKE_VERSION={version}",
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_failed_version_sort_reports_the_missing_tool(self):
        sort = self.home / "sort"
        sort.write_text("#!/bin/sh\nexit 2\n")
        sort.chmod(0o700)
        self.reject(self.home, "-n", error="sort -V")

    def test_unsafe_paths_fail_before_ssh(self):
        (self.home / "ssh").write_text('#!/bin/sh\ntouch "$HOME/contacted"\nexit 2\n')
        # A remote rsync can expand e.g. /fak[e] to /fake even with -s.
        unsafe = ["", "relative", "/", "//", "/./", "/tmp/..", "/fak[e]"]
        unsafe.extend(f"/a{c}b" for c in "*?[]\\\"'$`\t\n")
        unsafe.extend(f"/a{c}b" for c in "\x85\x9b\u2028\u2029")
        for path in unsafe:
            with self.subTest(path=path):
                self.reject(path)
                self.assertFalse((self.home / "contacted").exists())

    def test_invalid_stack_never_falls_back_to_full_transfer(self):
        (self.home / "ssh").write_text('#!/bin/sh\ntouch "$HOME/contacted"\nexit 2\n')
        (self.home / "app/.env").write_text("TEST=1\n")
        self.env["SECRETS_SOURCE"] = "."
        for target, stack in product(
            ("deploy", "secrets.push"), ("", "app app", "app%", "../app")
        ):
            with self.subTest(target=target, stack=stack):
                self.reject(
                    self.home / "remote", f"STACK={stack}", target=target, error="stack"
                )
                self.assertFalse((self.home / "contacted").exists())

    def test_remote_path_resolving_to_root_fails_before_rsync(self):
        link = self.home / "remote"
        link.symlink_to("/")
        self.reject(link)


@unittest.skipUnless(shutil.which("rsync"), "requires rsync")
class DeploymentTest(unittest.TestCase):
    def test_full_deploy_keeps_agent_instructions_local_and_allows_reinit(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, remote = home / "repo", home / "host"
        (src / "app").mkdir(parents=True)
        copy_deploy_files(src)
        for name in ("networks.sh", "app/compose.yaml", "app/.env.example"):
            (src / name).write_text("fixture")
        (src / "AGENTS.md").write_text("workstation")
        (src / "CLAUDE.md").symlink_to("AGENTS.md")
        env = deployment_env(home)

        run_deploy(src, env, remote, "deploy").check_returncode()
        instructions = (remote / "AGENTS.md", remote / "CLAUDE.md")
        for path in instructions:
            self.assertFalse(path.exists() or path.is_symlink())

        # A root symlink would prevent adoption after a lost marker.
        (remote / MARKER).unlink()
        run_deploy(src, env, remote, "deploy.init").check_returncode()
        self.assertEqual((remote / MARKER).read_bytes(), MARKER_DATA)

        for path in instructions:
            path.write_text("existing")
        run_deploy(src, env, remote, "deploy").check_returncode()
        for path in instructions:
            self.assertFalse(path.is_symlink())
            self.assertEqual(path.read_text(), "existing")

    def test_deploy_sends_stack_scripts_and_tests_but_skips_root_tools(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src = home / "repo"
        for folder in ("scripts", "tests"):
            (src / "backrest" / folder).mkdir(parents=True)
            (src / "backrest" / folder / "stack.sh").write_text("updated")
            (src / folder).mkdir()
            (src / folder / "local.py").touch()
        (src / "backrest/compose.yaml").touch()
        copy_deploy_files(src)
        env = deployment_env(home)
        for mode, args in (("scoped", ("STACK=backrest",)), ("full", ())):
            with self.subTest(mode=mode):
                remote = home / mode
                remote.mkdir()
                (remote / MARKER).write_bytes(MARKER_DATA)
                script = remote / "backrest/scripts/stack.sh"
                script.parent.mkdir(parents=True)
                script.write_text("stale")
                preview = run_deploy(src, env, remote, "deploy.diff", *args)
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertIn("scripts/stack.sh", preview.stdout)
                self.assertEqual(script.read_text(), "stale")
                result = run_deploy(src, env, remote, "deploy", *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                for folder in ("scripts", "tests"):
                    self.assertFalse((remote / folder).exists())
                    file = remote / "backrest" / folder / "stack.sh"
                    self.assertEqual(file.read_text(), "updated")

    def test_deploy_ignores_ruff_caches_at_every_depth(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src = home / "repo"
        caches = (".ruff_cache", "app/.ruff_cache", "app/tests/.ruff_cache")
        for cache in caches:
            (src / cache).mkdir(parents=True)
            (src / cache / "local").write_text("workstation")
        (src / "app/compose.yaml").touch()
        copy_deploy_files(src)
        env = deployment_env(home)

        for mode, args in (("full", ()), ("scoped", ("STACK=app",))):
            with self.subTest(mode=mode):
                remote = home / mode
                existing = remote / "app/tests/.ruff_cache"
                existing.mkdir(parents=True)
                (existing / "server").write_text("keep")
                (remote / MARKER).write_bytes(MARKER_DATA)

                preview = run_deploy(src, env, remote, "deploy.diff", *args)
                preview.check_returncode()
                self.assertNotIn(".ruff_cache", preview.stdout)
                run_deploy(src, env, remote, "deploy", *args).check_returncode()
                self.assertTrue((remote / "app/compose.yaml").is_file())
                for cache in caches:
                    self.assertFalse((remote / cache / "local").exists())
                self.assertEqual((existing / "server").read_text(), "keep")

    def test_first_deploy_marks_the_root_and_protects_the_marker(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src = home / "repo"
        (src / "app").mkdir(parents=True)
        (src / "app/compose.yaml").touch()
        copy_deploy_files(src)
        env = deployment_env(home)
        # A workstation's default SSH profile could resolve the same host
        # alias to a different machine than the one the preflight checked.
        env["RSYNC_RSH"] = "false"
        for existing, args in product((False, True), ((), ("STACK=app",))):
            with self.subTest(existing=existing, args=args):
                remote = home / f"new host {existing}-{len(args)}"
                if existing:
                    remote.mkdir()
                run_deploy(src, env, remote, "deploy.diff", *args).check_returncode()
                self.assertEqual(remote.exists(), existing)
                if existing:
                    self.assertEqual(list(remote.iterdir()), [])
                run_deploy(src, env, remote, "deploy", *args).check_returncode()
                self.assertEqual((remote / MARKER).read_bytes(), MARKER_DATA)
                self.assertTrue((remote / "app/compose.yaml").exists())
                self.assertEqual((remote / "Makefile").exists(), not args)
                (src / MARKER).write_text("stale")
                run_deploy(src, env, remote, "deploy", *args).check_returncode()
                self.assertEqual((remote / MARKER).read_bytes(), MARKER_DATA)
                (src / MARKER).unlink()

    def test_deploy_preserves_live_settings_and_runtime_state(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src = home / "repo"
        (src / "app/config").mkdir(parents=True)
        copy_deploy_files(src)
        env = deployment_env(home)
        (src / "app/compose.yaml").touch()
        (src / "app/config/managed.txt").write_text("updated")
        (src / "app/config/store").mkdir()
        settings = (
            "config/store/db",
            "config/.scheduler.pid",
            "config/active.guard",
            ".env",
            "compose.override.yaml",
            "config/gdrive.filter",
            "config/config.json",
            "config/config.yaml",
            "config/homelab.yml",
            "config/rclone.conf",
        )
        for name in settings:
            (src / "app" / name).write_text("stale")
        for mode, args in (("full", ()), ("scoped", ("STACK=app",))):
            with self.subTest(mode=mode):
                remote = home / mode
                app = remote / "app"
                (app / "config/store").mkdir(parents=True)
                (remote / MARKER).write_bytes(MARKER_DATA)
                (app / "obsolete").touch()
                (app / "config/managed.txt").write_text("old")
                for name in settings:
                    (app / name).write_text("live")

                run_deploy(src, env, remote, "deploy", *args).check_returncode()
                for name in settings:
                    self.assertEqual((app / name).read_text(), "live", name)
                self.assertEqual((app / "config/managed.txt").read_text(), "updated")
                self.assertTrue((app / "obsolete").exists())

    def test_deploy_detects_same_size_tag_change_with_matching_mtime(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, remote = home / "repo", home / "remote"
        for root in (src, remote):
            (root / "backrest").mkdir(parents=True)
        copy_deploy_files(src)
        (remote / MARKER).write_bytes(MARKER_DATA)
        env = deployment_env(home)
        compose = "backrest/compose.yaml"
        local, deployed = src / compose, remote / compose
        local.write_text("image: quiesce:0.2.0\n")
        previous = "image: quiesce:0.1.0\n"
        for args, listed in [((), compose), (("STACK=backrest",), "compose.yaml")]:
            with self.subTest(args=args):
                deployed.write_text(previous)
                shutil.copystat(local, deployed)
                preview = run_deploy(src, env, remote, "deploy.diff", *args)
                preview.check_returncode()
                self.assertIn(listed, preview.stdout.splitlines())
                self.assertEqual(deployed.read_text(), previous)

                run_deploy(src, env, remote, "deploy", *args).check_returncode()
                self.assertEqual(deployed.read_bytes(), local.read_bytes())
                preview = run_deploy(src, env, remote, "deploy.diff", *args)
                preview.check_returncode()
                self.assertNotIn(listed, preview.stdout.splitlines())

    def test_preview_keeps_remote_path_with_spaces_intact(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, remote, sibling = home / "repo", home / "new host", home / "new"
        (src / "app").mkdir(parents=True)
        (src / "app/compose.yaml").touch()
        copy_deploy_files(src)
        (remote / "app").mkdir(parents=True)
        (remote / MARKER).write_bytes(MARKER_DATA)
        (remote / "app/obsolete").touch()
        sibling.mkdir()
        (sibling / "keep").touch()
        env = deployment_env(home)
        for args in ([], ["STACK=app"]):
            with self.subTest(args=args):
                result = run_deploy(src, env, remote, "deploy.diff", *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("keep", result.stdout)
                self.assertIn("obsolete", result.stdout)
                self.assertTrue((remote / "app/obsolete").exists())

    def test_remote_root_link_cannot_redirect_secret_transfers(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, remote, outside = home / "repo", home / "new host", home / "other"
        (src / "cloud-sync/config").mkdir(parents=True)
        copy_deploy_files(src)
        (src / "cloud-sync/compose.yaml").touch()
        (src / "cloud-sync/.env").write_text("TEST=1\n")
        (src / "cloud-sync/config/rclone.conf").write_text("fixture")
        outside.mkdir()
        remote.symlink_to(outside, target_is_directory=True)
        env = deployment_env(home, deny_rsync=True)
        env["SECRETS_SOURCE"] = "."
        for target, suffix in product(
            ("secrets.push", "secrets.pull", "secrets.seed-rclone"), ("", "/", "///")
        ):
            with self.subTest(target=target, suffix=suffix):
                result = run_deploy(src, env, str(remote) + suffix, target)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((home / "transferred").exists())
                self.assertIn("DEPLOY_PATH", result.stderr)

    def test_remote_stack_link_cannot_redirect_deploy_or_secret_transfer(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, remote, outside = home / "repo", home / "new host", home / "other"
        (src / "cloud-sync").mkdir(parents=True)
        copy_deploy_files(src)
        (src / "cloud-sync/compose.yaml").touch()
        remote.mkdir()
        (remote / MARKER).write_bytes(MARKER_DATA)
        outside.mkdir()
        marker = outside / "retained.txt"
        marker.write_text("untouched")
        (remote / "cloud-sync").symlink_to(outside)
        env = deployment_env(home, deny_rsync=True)
        env["SECRETS_SOURCE"] = "."
        for target in (
            "deploy.diff",
            "deploy",
            "secrets.push",
            "secrets.pull",
            "secrets.seed-rclone",
        ):
            for args in ([], ["STACK=cloud-sync"]):
                result = run_deploy(src, env, remote, target, *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("symlink", result.stderr)
                self.assertFalse((home / "transferred").exists())
                self.assertEqual(list(outside.iterdir()), [marker])
                self.assertTrue((remote / "cloud-sync").is_symlink())

    def test_deploy_rejects_linked_stack_before_rsync(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, remote, outside = home / "repo", home / "remote", home / "outside"
        src.mkdir()
        copy_deploy_files(src)
        for folder in (outside, remote / "app"):
            folder.mkdir(parents=True)
            (folder / "compose.yaml").write_text(folder.name)
        (outside / "private.log").write_text("private")
        (remote / MARKER).write_bytes(MARKER_DATA)
        (src / "app").symlink_to(outside)
        env = deployment_env(home, deny_rsync=True)
        for target in ("deploy.diff", "deploy"):
            for args in ([], ["STACK=app"]):
                result = run_deploy(src, env, remote, target, *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("symlink", result.stderr)
                self.assertFalse((home / "transferred").exists())
                self.assertEqual((remote / "app/compose.yaml").read_text(), "app")
                self.assertFalse((remote / "app/private.log").exists())

    def test_deploy_preserves_the_host_quiesce_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "repo"
            remote = Path(tmp) / "remote"
            client = Path("backrest/bin/quiesce")
            for root in (src, remote):
                (root / client).parent.mkdir(parents=True)
            copy_deploy_files(src)
            (remote / MARKER).write_bytes(MARKER_DATA)
            (remote / client).write_text("running")
            staged = remote / "backrest/bin/.quiesce.01234567"
            staged.write_text("pending")
            (src / client).write_text("stale build")
            stamp = client.with_name(".quiesce.plan")
            (remote / stamp).write_text("verified plan")
            (src / stamp).write_text("stale plan")
            compose = Path("backrest/compose.yaml")
            (src / compose).touch()
            env = deployment_env(Path(tmp))
            command = ["make", "deploy", "DEPLOY_HOST=stub", f"DEPLOY_PATH={remote}"]
            for checkout in ("stale", "clean"):
                if checkout == "clean":
                    (src / client).unlink()
                    (src / stamp).unlink()
                    (src / client).parent.rmdir()
                for args in [(), ("STACK=backrest",)]:
                    with self.subTest(checkout=checkout, args=args):
                        subprocess.run(
                            [*command, *args],
                            cwd=src,
                            env=env,
                            check=True,
                            stdout=subprocess.DEVNULL,
                        )
                        (remote / compose).unlink()
                        self.assertEqual((remote / client).read_text(), "running")
                        self.assertEqual(staged.read_text(), "pending")
                        self.assertEqual((remote / stamp).read_text(), "verified plan")

    def test_secret_ownership_requires_a_complete_script_and_successful_chown(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, remote = home / "repo", home / "remote host"
        for root in (src, remote):
            for stack in ("app", "cloud-sync"):
                (root / stack / "config").mkdir(parents=True)
                (root / stack / "compose.yaml").touch()
                (root / stack / ".env").write_text("PUID=123\nPGID=456\n")
        (src / "cloud-sync/config/rclone.conf").write_text("seed")
        copy_deploy_files(src)
        env = deployment_env(home)
        log = home / "chowns"
        calls = ["-R 123:456 cloud-sync/.env", "-R 123:456 cloud-sync/config"]
        expected = {"ok": calls, "failure": calls[:1]}
        incomplete = ("prefix", "no_footer", "wrong_footer", "crlf", "after_footer")
        for target, case in product(
            ("secrets.push", "secrets.seed-rclone"),
            ("ok", "empty", *incomplete, "disconnect", "failure"),
        ):
            with self.subTest(target=target, case=case):
                log.write_text("")
                result = run_deploy(
                    src,
                    dict(env, CHOWN_CASE=case),
                    remote,
                    target,
                    "SECRETS_SOURCE=.",
                    "STACK=cloud-sync",
                )
                self.assertEqual(result.returncode == 0, case == "ok", result.stderr)
                self.assertEqual(log.read_text().splitlines(), expected.get(case, []))
                if case == "empty":
                    self.assertIn("Missing secrets-chown.sh over SSH", result.stderr)
                if case in incomplete:
                    self.assertIn("Incomplete secrets-chown.sh over SSH", result.stderr)

        log.write_text("")
        result = run_deploy(src, env, remote, "secrets.push", "SECRETS_SOURCE=.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(
            log.read_text().splitlines(),
            ["-R 123:456 app/.env", "-R 123:456 app/config", *calls],
        )

    def test_first_push_refresh_and_stack_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            src = home / "repo"
            remote = home / "new host"
            xdg = home / "xdg"
            src.mkdir()
            remote.mkdir()
            copy_deploy_files(src)
            env = deployment_env(home)
            files = [
                "backrest/config/config.json",
                "backrest/.env",
                "gatus/config/config.yaml",
                "notify/config/homelab.yml",
                "cloud-sync/config/gdrive.filter",
            ]
            for name in files:
                render = xdg / "homelab" / name
                render.parent.mkdir(parents=True, exist_ok=True)
                render.write_text("new")
                render.chmod(0o600)
                stack = src / name.split("/")[0]
                stack.mkdir(exist_ok=True)
                (stack / "compose.yaml").touch()
            token = src / "cloud-sync/config/rclone.conf"
            token.parent.mkdir()
            token.write_text("runtime")
            (xdg / "homelab/cloud-sync/config/rclone.conf").write_text("stale")

            def push(*args, target="secrets.push"):
                subprocess.run(
                    [
                        "make",
                        target,
                        "DEPLOY_HOST=stub",
                        f"DEPLOY_PATH={remote}",
                        *args,
                    ],
                    cwd=src,
                    env=env,
                    check=True,
                    capture_output=True,
                )

            env["SECRETS_SOURCE"] = str(xdg / "homelab")
            push("STACK=backrest")
            self.assertFalse((src / files[2]).exists())
            self.assertFalse((remote / "gatus").exists())
            for tree in (src, remote):
                self.assertEqual((tree / files[0]).read_text(), "new")
                for name in files[:2]:
                    dest = tree / name
                    if name == files[0]:
                        dest.write_text("old")
                    dest.chmod(0o644)
                    os.utime(dest, (2000000000, 2000000000))
            push()
            for tree in (src, remote):
                for name in files:
                    self.assertEqual((tree / name).read_text(), "new")
                    self.assertEqual(stat.S_IMODE((tree / name).stat().st_mode), 0o600)
            host_token = remote / token.relative_to(src)
            self.assertFalse(host_token.exists())
            push(target="secrets.seed-rclone")
            self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)
            self.assertEqual(host_token.read_text(), "runtime")
            self.assertEqual(stat.S_IMODE(host_token.stat().st_mode), 0o600)
            host_token.write_text("refreshed")
            push()
            push("STACK=cloud-sync")
            push(target="secrets.seed-rclone")
            self.assertEqual(host_token.read_text(), "refreshed")
            self.assertEqual(token.read_text(), "runtime")
            remote.chmod(0o777)
            src.chmod(0o700)
            token.chmod(0o644)
            push("STACK=cloud-sync", target="secrets.pull")
            self.assertEqual(token.read_text(), "refreshed")
            self.assertEqual(stat.S_IMODE(src.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)
            token.parent.rename(home / "other")
            token.parent.symlink_to(home / "other")
            for target in ("secrets.push", "secrets.seed-rclone", "secrets.pull"):
                with (
                    self.subTest(target=target),
                    self.assertRaises(subprocess.CalledProcessError),
                ):
                    push("STACK=cloud-sync", target=target)

    def test_only_selected_stack_files_travel_in_either_direction(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        src, remote = home / "repo", home / "remote"
        render = home / "xdg/homelab"
        for root in (src, remote, render):
            (root / "app").mkdir(parents=True)
            (root / "app/.env").write_text("current")
        (src / "app/compose.yaml").touch()
        copy_deploy_files(src)
        override = Path("app/compose.override.yaml")
        (src / override).write_text("stale")
        (remote / override).write_text("live")
        unrelated = (
            ".other/.env",
            "app/nested/.env",
            "unrelated/config/key.json",
            "app/config/.private.json",
        )
        for tree in (src, render):
            for name in unrelated:
                (tree / name).parent.mkdir(parents=True)
                (tree / name).write_text("private")

        def run(*args, check=True):
            return subprocess.run(
                [
                    "make",
                    *args,
                    "DEPLOY_HOST=stub",
                    f"DEPLOY_PATH={remote}",
                ],
                cwd=src,
                env=deployment_env(home),
                check=check,
                capture_output=True,
            )

        self.assertNotEqual(run("secrets.push", check=False).returncode, 0)
        run("secrets.push", f"SECRETS_SOURCE={render}")
        self.assertEqual((remote / override).read_text(), "live")
        (render / "app/.env").unlink()
        self.assertNotEqual(
            run(
                "secrets.push", "STACK=app", f"SECRETS_SOURCE={render}", check=False
            ).returncode,
            0,
        )
        run("secrets.push", "SECRETS_SOURCE=.")
        self.assertEqual(stat.S_IMODE((src / override).stat().st_mode), 0o600)
        self.assertEqual((remote / override).read_text(), "stale")
        for name in unrelated:
            self.assertFalse((remote / name).exists())
            (remote / name).parent.mkdir(parents=True)
            (remote / name).write_text("other")
        run("secrets.pull")
        for name in unrelated:
            self.assertEqual((src / name).read_text(), "private")


@unittest.skipUnless(sys.platform == "linux", "simulates the Linux Docker host")
class BackrestStartTest(unittest.TestCase):
    KOMODO = (
        "docker compose -p backrest -f compose.yaml -f compose.override.yaml --env-file .env"
    ).split()
    STATUS = "exec quiesce /quiesce status --socket /run/quiesce/control.sock --json"

    @classmethod
    def setUpClass(cls):
        # Exercise the shell allowlist for every project registered with a guard.
        policy = runpy.run_path(str(ROOT / "scripts/komodo_check.py"))
        cls.TARGETS = {}
        for project in policy["QUIESCE_GUARD"]:
            args = ["docker", "compose", "-p", project]
            for path in policy["compose_files"](project):
                args.extend(["-f", path])
            cls.TARGETS[project] = [*args, "--env-file", ".env"]

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stack = self.home / "backrest"
        (stack / "scripts").mkdir(parents=True)
        copy_deploy_files(self.home)
        shutil.copyfile(ROOT / "backrest/compose.yaml", stack / "compose.yaml")
        self.plan = stack / "quiesce.yaml"
        shutil.copyfile(ROOT / "backrest/quiesce.yaml", self.plan)
        self.stamp = stack / "bin/.quiesce.plan"
        self.instance = self.home / "instance"
        self.instance.write_text("original first-start\n")
        shutil.copyfile(ROOT / "backrest/scripts/up.sh", stack / "scripts/up.sh")
        shutil.copyfile(
            ROOT / "backrest/scripts/komodo-up.sh", stack / "scripts/komodo-up.sh"
        )
        (stack / "compose.override.yaml").write_text("services: {}\n")
        (stack / ".env").write_text("TZ=UTC\n")
        for project, command in self.TARGETS.items():
            target = self.home / project
            target.mkdir()
            (target / "compose.yaml").write_text("services: {}\n")
            (target / ".env").write_text("TZ=UTC\n")
            if "compose.override.yaml" in command:
                (target / "compose.override.yaml").write_text("services: {}\n")
        self.client = stack / "bin/quiesce"
        self.calls = self.home / "calls"
        self.daemon = self.home / "daemon"
        self.stopped = self.home / "stopped"
        # Record the workstation check alongside the fake host's Docker calls.
        (self.home / "scripts/backup_preflight.py").write_text(
            r"""import os
from pathlib import Path

def check(remote):
    assert remote.host == "stub" and Path(remote.root) == Path.home()
    with (Path.home() / "calls").open("a") as calls:
        print("preflight", file=calls)
    if os.environ["MODE"] == "preflight_failed":
        raise SystemExit("Backup due soon")
    if os.environ["MODE"] == "expired":
        return 1798208799999
    if os.environ["MODE"] == "upgrade":
        return 1798208800000
"""
        )
        (self.home / "date").write_text(
            '#!/bin/sh\n[ "$1" = +%s%3N ] && echo 1798208800000\n'
        )
        (self.home / "date").chmod(0o700)
        (self.home / "ssh").write_text(
            "#!/bin/bash\nset -eu\n[[ $1 != -t ]] || shift\n"
            '[[ $1 == stub ]]\nexec bash -ec "$2"\n'
        )
        (self.home / "docker").write_text(
            r"""#!/bin/bash
set -eu
if [[ ${KOMODO:-} == yes ]]; then
    echo "$*" >> "$HOME/docker-called"
    if [[ $1 == exec ]]; then
        case $MODE in
            busy) echo '{"phase":"backing_up"}' ;;
            malformed) echo '{"phase":"idle","unexpected":true}' ;;
            failed) echo '{"phase":"idle"}'; exit 1 ;;
            empty) ;;
            *) echo '{"phase":"idle"}' ;;
        esac
        exit 0
    fi
    if [[ ${2-} == -p ]]; then
        printf '%s\n' "$@"
        exit 0
    fi
    [[ $COMPOSE_PROJECT_NAME == backrest && $COMPOSE_PATH_SEPARATOR == : ]]
    [[ $COMPOSE_FILE == compose.yaml:compose.override.yaml ]]
    [[ $COMPOSE_ENV_FILES == .env && $COMPOSE_DISABLE_ENV_FILE == 0 ]]
    [[ $COMPOSE_REMOVE_ORPHANS == 0 ]]
fi
case "$*" in
    'compose pull')
        echo pull >> "$HOME/calls"
        [[ $MODE != pull_failed ]] ;;
    "compose ps --all --orphans --format {{.Service}}")
        case "$MODE" in
            orphan) printf '%s\n' backrest backup-guard ;;
            list_failed) exit 1 ;;
            fresh*) ;;
            *) echo backrest ;;
        esac ;;
    'compose config --images quiesce') echo quiesce:test ;;
    'create --network none quiesce:test') touch "$HOME/sample"; echo sample ;;
    'rm sample') rm "$HOME/sample" ;;
    'inspect -f {{.Image}} sample') echo new ;;
    'inspect -f {{.Image}} daemon'|'inspect -f {{.Image}} guard') cat "$HOME/daemon" ;;
    'inspect -f {{.Id}} {{.State.StartedAt}} '*) cat "$HOME/instance" ;;
    'cp sample:/quiesce '*)
        echo copy >> "$HOME/calls"
        printf '%s' new > "$3"
        [[ $MODE != partial ]] ;;
    'compose ps -q --all quiesce')
        if [[ $MODE == standalone_retry || ( $MODE != fresh* && $MODE != standalone* ) ]]; then
            echo guard
        fi ;;
    'compose ps -q --all backrest') if [[ $MODE != fresh* ]]; then echo owner; fi ;;
    'compose run --rm --no-deps -T --entrypoint ls backrest -A /var/lib/backup-hooks')
        if [[ $MODE == fresh_ticket ]]; then echo appdata.ticket; fi
        [[ $MODE != fresh_unknown ]] ;;
    'compose ps -q --status running quiesce')
        if [[ $MODE == not_recreated ]]; then echo guard; else echo daemon; fi ;;
    'inspect -f '*)
        state=running
        if [[ ${!#} == owner && -f $HOME/stopped ]]; then state=exited; fi
        case "$MODE" in
            standalone*) echo "$state /data " ;;
            python*) echo "$state /run/backup-control " ;;
            missing) echo "$state /run/quiesce " ;;
            *) echo "$state /run/quiesce /var/lib/backup-hooks " ;;
        esac ;;
    'top owner -eo pid,comm')
        echo 'PID COMMAND'
        echo '100 backrest'
        if [[ $MODE == standalone_busy ]]; then echo '110 restic'; fi ;;
    'compose exec -T quiesce /quiesce status '*)
        if [[ $MODE == python* && ! -s $HOME/daemon ]]; then exit 127; fi
        if [[ $MODE == busy || ( $MODE == recovery && -s $HOME/daemon ) ]]; then
            echo '{"phase":"backing_up"}'
        else
            echo '{"phase":"idle"}'
        fi ;;
    'cp owner:/var/lib/backup-hooks -')
        [[ $MODE != standalone* && $MODE != python* && $MODE != unreadable ]]
        mkdir -p "$HOME/backup-hooks"
        if [[ $MODE == ticket || ( $MODE == race && -f $HOME/stopped ) ]]; then
            touch "$HOME/backup-hooks/.appdata.ticket"
        fi
        tar -C "$HOME" -cf - backup-hooks ;;
    'cp '*':/run/backup-control -')
        [[ $MODE == python* ]]
        mkdir -p "$HOME/legacy"
        if [[ $MODE == python_pending ]]; then touch "$HOME/legacy/stopped.json"; fi
        tar -C "$HOME/legacy" -cf - . ;;
    'compose stop backrest')
        echo stop >> "$HOME/calls"
        if [[ $MODE != stop_failed ]]; then touch "$HOME/stopped"; fi ;;
    'compose up '*' quiesce')
        [[ $MODE == fresh || -f $HOME/stopped ]]
        echo "$*" >> "$HOME/calls"
        if [[ $* == *--force-recreate* && $MODE != not_recreated ]]; then
            echo "$BASHPID new-start" > "$HOME/instance"
        fi
        if [[ $MODE == changed_plan ]]; then echo '# changed' >> quiesce.yaml; fi
        if [[ $MODE == moved ]]; then echo moved; else echo new; fi > "$HOME/daemon" ;;
    'compose up '*' backrest')
        test -x bin/quiesce
        [[ $(cat bin/quiesce) == "$(cat "$HOME/daemon")" ]]
        echo "$*" >> "$HOME/calls"
        rm -f "$HOME/stopped" ;;
    *) exit 2 ;;
esac
"""
        )
        for name in ("ssh", "docker"):
            (self.home / name).chmod(0o700)

    def start(self, target, mode, args="--wait"):
        return subprocess.run(
            [
                "make",
                target,
                "DEPLOY_HOST=stub",
                f"DEPLOY_PATH={self.home}",
                f"ARGS={args}",
            ],
            cwd=self.home,
            env=dict(
                HOME=str(self.home),
                PATH=f"{self.home}:{os.environ['PATH']}",
                MODE=mode,
            ),
            capture_output=True,
            text=True,
        )

    def komodo(self, *args, mode="upgrade", project="backrest"):
        wrapper = "scripts/komodo-up.sh"
        if project != "backrest":
            wrapper = "../backrest/" + wrapper
        return subprocess.run(
            ["bash", wrapper, *args],
            cwd=self.home / project,
            env=dict(
                HOME=str(self.home),
                PATH=f"{self.home}:{os.environ['PATH']}",
                MODE=mode,
                KOMODO="yes",
                COMPOSE_PROJECT_NAME="other",
                COMPOSE_FILE="other.yaml",
                COMPOSE_REMOVE_ORPHANS="1",
            ),
            capture_output=True,
            text=True,
        )

    def test_komodo_config_never_resolves_secrets(self):
        for project, command in {"backrest": self.KOMODO, **self.TARGETS}.items():
            with self.subTest(project=project):
                result = self.komodo(*command, "config", project=project, mode="busy")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.splitlines(),
                    [*command[1:], "config", "--no-interpolate", "--no-env-resolution"],
                )
                self.assertFalse(self.calls.exists())

    def test_komodo_target_deploy_requires_successful_idle_just_before_up(self):
        calls = self.home / "docker-called"
        for project, command in self.TARGETS.items():
            with self.subTest(project=project):
                up = [*command, "up", "-d"]
                partial = self.komodo(*up, "--", project, project=project)
                self.assertNotEqual(partial.returncode, 0)
                self.assertFalse(calls.exists())
                for mode in ("busy", "malformed", "failed", "empty"):
                    blocked = self.komodo(*up, project=project, mode=mode)
                    self.assertNotEqual(blocked.returncode, 0, mode)
                    self.assertEqual(calls.read_text().splitlines(), [self.STATUS])
                    calls.unlink()
                result = self.komodo(*up, project=project)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    calls.read_text().splitlines(), [self.STATUS, " ".join(up[1:])]
                )
                calls.unlink()

    def test_komodo_project_must_match_the_stack_directory(self):
        for args in (["config"], ["up", "-d"]):
            result = self.komodo(*self.TARGETS["miniflux"], *args, project="rtorrent")
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.home / "docker-called").exists())

    def test_komodo_wrapper_rejects_projects_outside_the_guard_policy(self):
        for manifest in ROOT.glob("*/compose.yaml"):
            project = manifest.parent.name
            if project == "backrest" or project in self.TARGETS:
                continue
            with self.subTest(project=project):
                (self.home / project).mkdir()
                result = self.komodo("config", project=project)
                self.assertIn("Unexpected Komodo stack directory", result.stderr)

    def test_komodo_up_keeps_quiesce_checks_and_waits_for_backrest(self):
        args = [*self.KOMODO, "up", "-d"]
        busy = self.komodo(*args, mode="busy")
        self.assertNotEqual(busy.returncode, 0)
        self.assertIn("Quiesce is busy", busy.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["copy"])
        self.calls.unlink()
        result = self.komodo(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.calls.read_text().splitlines(),
            [
                "copy",
                "stop",
                "compose up -d --wait --no-deps --force-recreate quiesce",
                "compose up -d --no-deps --wait backrest",
            ],
        )

    def test_reload_plan_once_on_adoption_change_or_unverified_start(self):
        def update(*, recreate, komodo=True):
            self.calls.unlink(missing_ok=True)
            if komodo:
                result = self.komodo(*self.KOMODO, "up", "-d")
            else:
                result = self.start("update.backrest", "upgrade", "")
            self.assertEqual(result.returncode, 0, result.stderr)
            up, scheduler = self.calls.read_text().splitlines()[-2:]
            self.assertTrue(up.endswith(" quiesce"))
            self.assertEqual("--force-recreate" in up, recreate)
            self.assertNotIn("--force-recreate", scheduler)

        update(recreate=True)
        update(recreate=False)
        original = self.plan.read_text()
        replacement = self.plan.with_suffix(".new")
        replacement.write_text(original + "# changed by rsync\n")
        replacement.replace(self.plan)
        update(recreate=True)
        update(recreate=False, komodo=False)
        self.plan.write_text(original)
        update(recreate=True, komodo=False)
        update(recreate=False)
        container, started = self.instance.read_text().split()
        self.instance.write_text(f"{container} restarted\n")
        update(recreate=True)
        self.instance.write_text(f"replacement {started}\n")
        update(recreate=True)
        self.stamp.write_text("")
        update(recreate=True)

    def test_plan_verification_failure_keeps_scheduler_stopped_until_retry(self):
        for mode, message in (
            ("changed_plan", "plan changed"),
            ("not_recreated", "not recreated"),
        ):
            with self.subTest(mode=mode):
                self.plan.write_text(self.plan.read_text() + "# new plan\n")
                previous = self.stamp.read_bytes() if self.stamp.exists() else None
                result = self.komodo(*self.KOMODO, "up", "-d", mode=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertTrue(self.stopped.exists())
                if previous is None:
                    self.assertFalse(self.stamp.exists())
                else:
                    self.assertEqual(self.stamp.read_bytes(), previous)
                retry = self.komodo(*self.KOMODO, "up", "-d")
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertFalse(self.stopped.exists())
                self.assertIn(
                    "--force-recreate", self.calls.read_text().splitlines()[-2]
                )

    def test_missing_empty_or_linked_plan_stops_before_touching_services(self):
        self.plan.unlink()
        for mode in ("missing", "empty", "linked"):
            with self.subTest(mode=mode):
                if mode == "empty":
                    self.plan.touch()
                if mode == "linked":
                    self.plan.unlink()
                    self.plan.symlink_to(ROOT / "backrest/quiesce.yaml")
                result = self.komodo(*self.KOMODO, "up", "-d")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("quiesce.yaml", result.stderr)
                self.assertFalse(self.calls.exists())

    def test_komodo_rejects_other_commands_before_docker(self):
        up = [*self.KOMODO, "up", "-d"]
        # Changing a single word, including a project or file name, must fail.
        changed = [up[:i] + ["other"] + up[i + 1 :] for i in range(len(up))]
        for args in (
            [],
            self.KOMODO,
            *changed,
            ["docker compose", *up[2:]],
            [*self.KOMODO, "config", "--environment"],
            [*self.KOMODO, "down"],
            [*self.KOMODO, "up -d"],
            [*up, "--force-recreate"],
            [*up, "--", "backrest"],
            [*up, "; touch ../executed"],
        ):
            with self.subTest(args=args):
                result = self.komodo(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Expected Komodo", result.stderr)
        self.assertFalse((self.home / "docker-called").exists())
        self.assertFalse((self.home / "executed").exists())

    def test_komodo_requires_the_deployed_stack_files(self):
        stack = self.home / "backrest"
        (stack / "compose.override.yaml").unlink()
        for args in (["config"], ["up", "-d"]):
            with self.subTest(args=args):
                result = self.komodo(*self.KOMODO, *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("compose.override.yaml", result.stderr)
        self.assertFalse((self.home / "docker-called").exists())

    def test_start_upgrade_and_legacy_migration(self):
        for mode in ("fresh", "standalone", "python", "upgrade"):
            with self.subTest(mode=mode):
                target = "update.backrest" if mode == "upgrade" else "up.backrest"
                result = self.start(target, mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.client.read_text(), "new")
                self.assertFalse((self.home / "sample").exists())
                self.assertFalse(self.stopped.exists())
                calls = self.calls.read_text().splitlines()
                expected = ["pull", "preflight"] if mode == "upgrade" else []
                expected.append("copy")
                if mode != "fresh":
                    expected.append("stop")
                self.assertEqual(calls[:-2], expected)
                self.assertTrue(calls[-2].endswith(" quiesce"))
                self.assertEqual(calls[-1], "compose up -d --no-deps --wait backrest")
                self.calls.unlink()
                self.daemon.unlink()

    def test_update_stops_before_startup_on_pull_or_preflight_failure(self):
        self.client.parent.mkdir()
        self.client.write_text("installed")
        self.daemon.write_text("installed")
        for mode, calls in (
            ("pull_failed", ["pull"]),
            ("preflight_failed", ["pull", "preflight"]),
            ("expired", ["pull", "preflight"]),
        ):
            with self.subTest(mode=mode):
                self.calls.unlink(missing_ok=True)
                result = self.start("update.backrest", mode, "")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls.read_text().splitlines(), calls)
                if mode == "preflight_failed":
                    self.assertIn("Backup due soon", result.stderr)
                if mode == "expired":
                    self.assertIn("window expired", result.stderr)
                self.assertFalse(self.stopped.exists())
                self.assertEqual(self.client.read_text(), "installed")
                self.assertEqual(self.daemon.read_text(), "installed")

    def test_old_service_or_failed_inventory_preserves_running_pair(self):
        self.client.parent.mkdir()
        self.client.write_text("installed")
        for mode, target in product(
            ("orphan", "list_failed"), ("up.backrest", "update.backrest")
        ):
            with self.subTest(mode=mode, target=target):
                self.calls.unlink(missing_ok=True)
                args = "--wait quiesce" if target == "up.backrest" else ""
                result = self.start(target, mode, args)
                self.assertNotEqual(result.returncode, 0)
                error = "Cannot list" if mode == "list_failed" else "backup-guard"
                self.assertIn(error, result.stderr)
                if target == "update.backrest":
                    self.assertEqual(
                        self.calls.read_text().splitlines(), ["pull", "preflight"]
                    )
                else:
                    self.assertFalse(self.calls.exists())
                self.assertFalse(self.stopped.exists())
                self.assertFalse(self.daemon.exists())
                self.assertEqual(self.client.read_text(), "installed")

    def test_force_recreate_only_the_daemon(self):
        # A missing plan record alone would already force a recreation.
        first = self.start("up.backrest", "upgrade")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.calls.unlink()
        args = "--force-recreate quiesce --wait"
        result = self.start("up.backrest", "upgrade", args)
        self.assertEqual(result.returncode, 0, result.stderr)
        copy, stop, up, start = self.calls.read_text().splitlines()
        self.assertEqual((copy, stop), ("copy", "stop"))
        self.assertIn("--force-recreate", up)
        self.assertTrue(up.endswith(" quiesce"))
        self.assertEqual(start, "compose up -d --wait --no-deps --no-recreate backrest")

    def test_unsafe_compose_arguments_fail_before_stopping(self):
        for args in (
            "backup-guard",
            "'--wait quiesce'",  # One invalid argument, not two valid ones.
            "--wait backrest quiesce",
            "quiesce quiesce",
            "--no-recreate",
            "--scale backrest=2",
        ):
            with self.subTest(args=args):
                result = self.start("up.backrest", "upgrade", args)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.calls.exists())

    def test_concurrent_upgrade_cannot_replace_the_daemon(self):
        stack = os.open(self.home / "backrest", os.O_RDONLY)
        self.addCleanup(os.close, stack)
        fcntl.flock(stack, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = self.start("up.backrest", "upgrade")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lock", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_down_can_leave_a_ticket_even_when_no_container_exists(self):
        for mode in ("fresh_ticket", "fresh_unknown"):
            with self.subTest(mode=mode):
                result = self.start("up.backrest", mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ticket", result.stderr)
                self.assertFalse(self.daemon.exists())
                self.assertFalse(self.client.exists())

    def test_plan_change_does_not_start_a_stopped_scheduler_or_migrate(self):
        args = "--force-recreate --no-deps --wait quiesce"
        self.stopped.touch()
        result = self.start("up.backrest", "standalone", args)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("full make up.backrest", result.stderr)
        self.assertFalse(self.daemon.exists())
        result = self.start("up.backrest", "upgrade", args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.stopped.exists())
        self.assertEqual(self.client.read_text(), "new")

    def test_first_migration_can_resume_after_daemon_installed(self):
        self.stopped.touch()
        self.daemon.write_text("new")
        result = self.start("up.backrest", "standalone_retry")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.stopped.exists())
        self.assertNotIn("preflight", self.calls.read_text().splitlines())

    def test_preflight_failure_preserves_working_pair(self):
        self.client.parent.mkdir()
        self.client.write_text("installed")
        self.daemon.write_text("installed")
        for mode, error in [
            ("busy", "busy"),
            ("partial", "Cannot copy"),
            ("ticket", "ticket"),
            ("missing", "ticket"),
            ("unreadable", "Cannot inspect"),
            ("standalone_busy", "busy"),
            ("python_pending", "journal"),
        ]:
            with self.subTest(mode=mode):
                self.calls.unlink(missing_ok=True)
                result = self.start("up.backrest", mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse(self.stopped.exists())
                self.assertEqual(self.daemon.read_text(), "installed")
                self.assertEqual(self.client.read_text(), "installed")
                self.assertEqual(list(self.client.parent.iterdir()), [self.client])
                self.assertFalse((self.home / "sample").exists())
                self.assertEqual(self.calls.read_text().splitlines(), ["copy"])

    def test_stopped_backrest_without_client_preserves_pending_ticket(self):
        self.stopped.touch()
        ticket = self.home / "backup-hooks/appdata.ticket"
        ticket.parent.mkdir()
        ticket.write_text("pending")

        result = self.start("up.backrest", "upgrade")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outstanding Quiesce ticket", result.stderr)
        self.assertEqual(ticket.read_text(), "pending")
        self.assertTrue(self.stopped.exists())
        self.assertFalse(self.client.exists())
        self.assertEqual(self.calls.read_text().splitlines(), ["copy"])

    def test_upgrade_failure_keeps_scheduler_stopped_until_retry(self):
        self.client.parent.mkdir()
        for mode, error in [("recovery", "busy"), ("moved", "image changed")]:
            with self.subTest(mode=mode):
                self.client.write_text("installed")
                result = self.start("up.backrest", mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertEqual(self.client.read_text(), "installed")
                self.assertEqual(
                    self.daemon.read_text().strip(),
                    "new" if mode == "recovery" else mode,
                )
                self.assertTrue(self.stopped.exists())
                result = self.start("up.backrest", "upgrade")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.stopped.exists())
                self.assertEqual(self.client.read_text(), "new")
                self.assertNotIn("preflight", self.calls.read_text().splitlines())
                self.daemon.unlink()

    def test_ticket_arriving_during_stop_blocks_upgrade_and_retry(self):
        for _ in range(2):
            result = self.start("up.backrest", "race")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ticket", result.stderr)
            self.assertTrue(self.stopped.exists())
            self.assertFalse(self.daemon.exists())

    def test_stop_must_have_taken_effect_before_replacing_daemon(self):
        result = self.start("up.backrest", "stop_failed")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not stop", result.stderr)
        self.assertFalse(self.daemon.exists())
