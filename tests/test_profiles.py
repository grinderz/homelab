"""Run Make against private profile fixtures with local rsync and a fake SSH host."""

import json
import re
import runpy
import shutil
import stat
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
deployment_env = runpy.run_path(str(ROOT / "backrest/tests/test_deploy.py"))[
    "deployment_env"
]
ENV = "notify/.env"
CHANNELS = "notify/config/homelab.yml"
OVERLAY = "komodo/config/stacks.yaml"


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)


def profile(host, remote, port=8000):
    return f"""
[data.hosts.{host}]
deploy_host = "stub"
deploy_path = {json.dumps(str(remote))}

[data.hosts.{host}.notify]
PORT = {port}

[[data.hosts.{host}.notify_channels]]
name = "test"
url = "http://example.invalid"
tags = ["primary"]
"""


class ProfileTransferTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = deployment_env(self.home)
        self.env["XDG_STATE_HOME"] = str(self.home / "state")
        self.repo = self.home / "repo"
        self.remote = self.home / "remote"
        self.remote.mkdir()
        (self.repo / "notify").mkdir(parents=True)
        for name in (
            "Makefile",
            "deploy-root.sh",
            "secrets-chown.sh",
            "notify/compose.yaml",
        ):
            shutil.copyfile(ROOT / name, self.repo / name)
        for directory in ("scripts", "chezmoi"):
            shutil.copytree(ROOT / directory, self.repo / directory)

        self.config = self.home / "private/chezmoi.toml"
        write(self.config, profile("nas", self.remote))
        self.legacy = Path(self.env["XDG_CONFIG_HOME"]) / "homelab"
        self.legacy.mkdir(parents=True)
        (self.legacy / "source").symlink_to(
            self.config.parent, target_is_directory=True
        )
        self.rendered = self.legacy / "hosts/nas"
        self.pulled = Path(self.env["XDG_STATE_HOME"]) / "homelab/hosts/nas/pulled"

    def make(self, *args, ok=True):
        result = subprocess.run(
            ["make", *args], cwd=self.repo, env=self.env, capture_output=True, text=True
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def render(self, config=None, host="nas", extra=()):
        # Simulate the user's local render independently of Make. Never run apply.
        data = tomllib.loads((config or self.config).read_text())["data"]
        target = self.legacy / "hosts" / host
        target.mkdir(parents=True, exist_ok=True)
        output = subprocess.check_output(
            [
                "chezmoi",
                "--config",
                "/dev/null",
                "--config-format",
                "toml",
                "--source",
                str(self.repo / "chezmoi"),
                "--destination",
                str(target),
                "--persistent-state",
                str(self.home / "state.db"),
                "--override-data",
                json.dumps(
                    {
                        "homelab": data["hosts"][host],
                        "stackNames": runpy.run_path(str(ROOT / "scripts/profile.py"))[
                            "STACKS"
                        ],
                    }
                ),
                "dump",
                "-f",
                "json",
                "-i",
                "files",
            ],
            cwd=self.repo,
            env=self.env,
        )
        files = json.loads(output)
        self.assertEqual(set(files), {ENV, CHANNELS, *extra})
        for name, metadata in files.items():
            write(target / name, metadata["contents"])

    def test_manual_push_requires_explicit_target_and_source(self):
        write(
            self.legacy / "config.mk", f"DEPLOY_HOST=stub\nDEPLOY_PATH={self.remote}\n"
        )
        write(self.legacy / ENV, "legacy")
        write(self.repo / ENV, "manual")
        target = ("DEPLOY_HOST=stub", f"DEPLOY_PATH={self.remote}")
        self.make("secrets.push", "SECRETS_SOURCE=.", ok=False)
        self.make("secrets.push", *target, ok=False)
        self.assertFalse((self.remote / ENV).exists())
        self.make("secrets.push", *target, "SECRETS_SOURCE=.")
        self.assertEqual((self.remote / ENV).read_text(), "manual")

    def test_profile_push_sends_only_current_settings_and_skips_checkout(self):
        self.render()
        ssh = self.home / "ssh"
        ssh.write_text(
            ssh.read_text().replace(
                '[ "$1" = stub ]', '[ "$PWD" = "$HOME/repo" ]\n[ "$1" = stub ]'
            )
        )
        write(self.repo / ENV, "unrelated checkout")
        write(self.legacy / ENV, "legacy")
        self.make("secrets.push", "HOST=nas")
        files = {
            str(p.relative_to(self.remote))
            for p in self.remote.rglob("*")
            if p.is_file()
        }
        self.assertEqual(files, {ENV, CHANNELS})
        for name in files:
            dest = self.remote / name
            self.assertEqual(dest.read_bytes(), (self.rendered / name).read_bytes())
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        self.assertEqual((self.repo / ENV).read_text(), "unrelated checkout")
        self.assertFalse((self.repo / CHANNELS).exists())
        self.assertCountEqual(
            (self.home / "chowns").read_text().splitlines(),
            ["-R 1000:1000 notify/.env", "-R 1000:1000 notify/config"],
        )

    def test_notify_owner_defaults_apply_per_field_and_only_to_notify(self):
        target = ("DEPLOY_HOST=stub", f"DEPLOY_PATH={self.remote}", "SECRETS_SOURCE=.")
        write(self.repo / CHANNELS, "channels")
        # Include a second stack in each push to catch a leaking default.
        write(self.repo / "other/compose.yaml", "services: {}\n")
        write(self.repo / "other/.env", "PORT=8080\n")
        log = self.home / "chowns"
        for dotenv, owner in (
            ("PUID=99\nPGID=100\n", "99:100"),
            ("PUID=99\n", "99:1000"),
            ("PUID=\nPGID=100\n", "1000:100"),
            ("PUID=0\nPGID=0\n", "0:0"),
        ):
            with self.subTest(owner=owner):
                write(self.repo / ENV, dotenv)
                log.write_text("")
                self.make("secrets.push", *target)
                self.assertCountEqual(
                    log.read_text().splitlines(),
                    [
                        f"-R {owner} notify/.env",
                        f"-R {owner} notify/config",
                        "-R 0:0 other/.env",
                    ],
                )

    def test_push_rechecks_whole_profile_after_ssh_with_one_render(self):
        (self.repo / "beszel").mkdir()
        shutil.copyfile(ROOT / "beszel/compose.yaml", self.repo / "beszel/compose.yaml")
        write(
            self.config,
            self.config.read_text().replace("http://example.invalid", "{{passp:test}}")
            + '\n[data.hosts.nas.beszel]\nDATA_DIR = "/srv/beszel"\n',
        )
        reader = self.home / "passp"
        write(
            reader,
            '#!/bin/sh\necho read >> "$HOME/reads"\necho http://example.invalid\n',
        )
        reader.chmod(0o700)
        reads = self.home / "reads"
        self.env["PROFILE_DIR"] = str(self.rendered)
        ssh = self.home / "ssh"
        original = ssh.read_text()
        for change in (
            'echo PORT=9000 > "$PROFILE_DIR/notify/.env"',
            'chmod 644 "$PROFILE_DIR/notify/config/homelab.yml"',
            'echo changed > "$PROFILE_DIR/beszel/.env"',
        ):
            with self.subTest(change=change):
                self.render(extra=("beszel/.env", "beszel/compose.override.yaml"))
                write(reads, "")
                ssh.write_text(
                    original.replace('"set -eu"*) ;;', f'"set -eu"*) {change} ;;')
                )
                result = self.make("secrets.push", "HOST=nas", "STACK=notify", ok=False)
                self.assertIn("Profile changed", result.stderr)
                self.assertEqual(reads.read_text(), "read\n")
                self.assertFalse(any(self.remote.iterdir()))
                self.assertFalse((self.home / "chowns").exists())

        ssh.write_text(original)
        self.render(extra=("beszel/.env", "beszel/compose.override.yaml"))
        write(reads, "")
        self.make("secrets.push", "HOST=nas", "STACK=notify")
        self.assertEqual(reads.read_text(), "read\n")
        self.assertTrue((self.remote / ENV).is_file())
        self.assertFalse((self.remote / "beszel").exists())

    def test_invalid_render_prevents_the_entire_push(self):
        self.render()
        write(self.remote / ENV, "live env")
        write(self.remote / CHANNELS, "live channels")
        extra = "notify/config/old.yml"
        channels = self.rendered / CHANNELS
        write(self.repo / CHANNELS, channels.read_text())
        for case in ("missing", "extra", "modified", "public", "stale"):
            with self.subTest(case=case):
                if case == "missing":
                    channels.unlink()
                elif case == "extra":
                    write(self.rendered / extra, "retired")
                elif case == "modified":
                    write(channels, "changed")
                elif case == "public":
                    channels.chmod(0o644)
                else:
                    write(self.config, profile("nas", self.remote, 9000))
                self.make("secrets.push", "HOST=nas", "STACK=notify", ok=False)
                self.assertEqual((self.remote / ENV).read_text(), "live env")
                self.assertEqual((self.remote / CHANNELS).read_text(), "live channels")
                self.assertFalse((self.remote / extra).exists())
                (self.rendered / extra).unlink(missing_ok=True)
                write(channels, (self.repo / CHANNELS).read_text())

    def test_deployment_target_cannot_come_from_shared_defaults(self):
        self.render()
        original = self.config.read_text()
        for key in ("deploy_host", "deploy_path"):
            with self.subTest(key=key):
                omitted = next(s for s in original.splitlines() if s.startswith(key))
                write(
                    self.config,
                    f"[data.defaults]\n{omitted}\n" + original.replace(omitted, ""),
                )
                self.make("secrets.push", "HOST=nas", ok=False)
                self.assertFalse((self.remote / ENV).exists())

    def test_deploy_cannot_delete_service_data_even_in_a_marked_checkout(self):
        (self.repo / "beszel").mkdir()
        shutil.copyfile(ROOT / "beszel/compose.yaml", self.repo / "beszel/compose.yaml")
        write(self.repo / "local.mk", "push-all: deploy\n")
        # An inherited default still belongs to the selected host.
        config = profile("nas", self.remote) + "\n[data.defaults.beszel]\nDATA_DIR = "
        write(self.config, config + json.dumps(f"{self.remote}-data"))
        self.make("config.check", "HOST=nas")
        self.make("deploy", "HOST=nas")
        database = self.remote / "beszel/data/data.db"
        write(database, "existing data")
        for path in ("./data", str(self.remote), str(database.parent), str(self.home)):
            with self.subTest(path=path):
                write(self.config, config + json.dumps(path))
                for goal in (
                    "config.check",
                    "deploy.diff",
                    "deploy.init",
                    "deploy",
                    "push-all",
                ):
                    self.make(goal, "HOST=nas", ok=False)
                self.make("deploy", "HOST=nas", "STACK=beszel", ok=False)
                self.assertEqual(database.read_text(), "existing data")
        self.make("ps", "HOST=nas")

    def test_deploy_preserves_previous_data_location_after_profile_change(self):
        write(self.repo / "beszel/compose.yaml", "services: {}\n")
        write(self.remote / ".homelab-deploy", "homelab-v1\n")
        write(self.remote / "beszel/.env", "DATA_DIR=./data\n")
        database = self.remote / "beszel/data/data.db"
        write(database, "existing data")
        write(
            self.config,
            profile("nas", self.remote)
            + '\n[data.hosts.nas.beszel]\nDATA_DIR="/srv/beszel"\n',
        )
        for args in (("STACK=beszel",), ()):
            with self.subTest(args=args):
                preview = self.make("deploy.diff", "HOST=nas", *args)
                self.make("deploy", "HOST=nas", *args)
                self.assertEqual(database.read_text(), "existing data")
                self.assertIn("host only (kept)", preview.stdout)
                self.assertIn("data/data.db", preview.stdout)
                self.assertNotIn("deleting ", preview.stdout)

    def test_deploy_checks_the_paths_of_the_original_target(self):
        # Simulate a TOML sync between Make loading the target and preflight.
        self.render()
        other = self.home / "other"
        write(self.home / "next.toml", profile("nas", other))
        write(
            self.repo / "local.mk",
            "deploy secrets.push secrets.pull secrets.seed-rclone: change\n"
            'change:\n\tcp "$(HOME)/next.toml" "$(HOMELAB_CONFIG)"\n',
        )
        for target in ("deploy", "secrets.push", "secrets.pull", "secrets.seed-rclone"):
            with self.subTest(target=target):
                write(self.config, profile("nas", self.remote))
                result = self.make(target, "HOST=nas", ok=False)
                self.assertIn("Deployment target changed", result.stderr)
                self.assertIn(str(other), self.config.read_text())
                self.assertEqual(list(self.remote.iterdir()), [])
                self.assertFalse(other.exists())
                self.assertFalse(self.pulled.exists())

    def test_managed_host_directories_are_literal_and_outside_deployment(self):
        module = runpy.run_path(str(ROOT / "scripts/profile.py"))
        settings = module["profile"](ROOT / "chezmoi.example.toml", "nas")
        check = module["validate_storage"]
        check(settings)  # APPDATA_DIR contains deploy_path in the example.
        for stack in module["STACKS"]:
            section = stack.replace("-", "_")
            for key, value in settings[section].items():
                if key == "ZONEINFO_DIR" or not str(value).startswith("/"):
                    continue
                changed = settings[section] | {key: settings["deploy_path"]}
                with (
                    self.subTest(section=section, key=key),
                    self.assertRaisesRegex(SystemExit, key),
                ):
                    check(settings | {section: changed})
        for stack, key, subdir in (
            ("beszel", "DATA_DIR", "agent"),
            ("rtorrent", "STATE_DIR", "data"),
        ):
            checkout = f"{settings[stack][key]}/{subdir}"
            with self.subTest(stack=stack), self.assertRaisesRegex(SystemExit, key):
                check(settings | {"deploy_path": checkout})
        for path in (
            "//srv/appdata/homelab",
            "/srv/data/../appdata/homelab",
            "/srv/$DIR",
            "/srv/appdata/homelab # data",
        ):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(SystemExit, "DATA_DIR"),
            ):
                check(settings | {"beszel": {"DATA_DIR": path}})

    def test_cloud_sync_owns_its_mirror_and_history_before_first_sync(self):
        module = runpy.run_path(str(ROOT / "scripts/profile.py"))
        settings = module["profile"](ROOT / "chezmoi.example.toml", "nas")
        # Backrest and Beszel can read the same trees. A sibling with
        # a common prefix is fine, even on a host without Backrest.
        module["validate"](settings)
        cloud = settings["cloud_sync"]
        standalone = {"deploy_path": settings["deploy_path"], "cloud_sync": cloud}
        module["validate"](standalone)
        for key, path in (
            ("HISTORY_DIR", cloud["DATA_DIR"]),
            ("HISTORY_DIR", cloud["DATA_DIR"] + "/yandex/history"),
            ("DATA_DIR", cloud["HISTORY_DIR"] + "/mirror"),
        ):
            with (
                self.subTest(key=key, path=path),
                self.assertRaisesRegex(SystemExit, "cloud-sync"),
            ):
                module["validate"](standalone | {"cloud_sync": cloud | {key: path}})

        for stack, key, path in (
            ("backrest", "REPO_DIR", "/srv/cloud/yandex/restic"),
            ("backrest", "DATA_DIR", "/srv/cloud-history/b"),
            ("miniflux", "DUMP_DIR", "/srv/cloud/gdrive/dumps"),
            ("rtorrent", "DOWNLOADS_DIR", "/srv/cloud-history"),
            ("cloud_sync", "DATA_DIR", "/srv/torrents/downloads/nested"),
        ):
            with (
                self.subTest(stack=stack, key=key),
                self.assertRaisesRegex(SystemExit, "cloud-sync"),
            ):
                module["validate"](settings | {stack: settings[stack] | {key: path}})

    def test_local_settings_cannot_select_a_host_implicitly(self):
        write(
            self.repo / "local.mk",
            f"HOST=nas\nDEPLOY_HOST=stub\nDEPLOY_PATH={self.remote}\n",
        )
        write(self.remote / ENV, "live env")
        self.make("secrets.pull", ok=False)
        self.assertFalse((self.repo / ENV).exists())
        self.assertFalse((self.pulled / ENV).exists())

    def test_host_selection_cannot_mix_profiles(self):
        self.render()
        other = self.home / "other"
        other.mkdir()
        write(self.config, self.config.read_text() + profile("backup", other, 9000))
        self.render(host="backup")
        self.env["HOST"] = "nas"
        self.make("secrets.push", ok=False)
        del self.env["HOST"]
        for override in (
            "DEPLOY_HOST=other",
            f"DEPLOY_PATH={other}",
            f"SECRETS_SOURCE={self.legacy}/hosts/backup",
        ):
            with self.subTest(override=override):
                self.make("secrets.push", "HOST=nas", override, ok=False)
        self.assertFalse((self.remote / ENV).exists())
        self.assertFalse((other / ENV).exists())
        self.make("secrets.push", "HOST=backup", "STACK=notify")
        self.assertIn("PORT=9000", (other / ENV).read_text())
        self.assertFalse((self.remote / ENV).exists())

    def test_config_check_uses_default_source_for_missing_and_empty_xdg(self):
        source = self.home / ".config/homelab/source"
        source.parent.mkdir(parents=True)
        (self.legacy / "source").rename(source)
        del self.env["XDG_CONFIG_HOME"]
        self.make("config.check", "HOST=nas")
        self.env["XDG_CONFIG_HOME"] = ""
        self.make("config.check", "HOST=nas")
        self.assertEqual(list(self.config.parent.iterdir()), [self.config])

    def test_selected_private_config_drives_render_and_deployment(self):
        other = self.home / "other server"
        other.mkdir()
        config = self.home / "custom.toml"
        write(config, profile("nas", other, 9000))
        self.render(config)
        self.make("secrets.push", "HOST=nas", f"HOMELAB_CONFIG={config}")
        self.assertIn("PORT=9000", (other / ENV).read_text())
        self.assertFalse((self.remote / ENV).exists())

    def test_compose_targets_validate_stacks_before_ssh(self):
        calls = self.home / "calls"
        ssh = self.home / "ssh"
        write(ssh, '#!/bin/sh\necho called >> "$HOME/calls"\nexit 1\n')
        ssh.chmod(0o700)
        for stack in (
            "notifz",
            "not%",
            "notify ",
            " notify",
            "notify notify",
            "../notify",
        ):
            with self.subTest(stack=stack):
                self.make(f"up.{stack}", "HOST=nas", ok=False)
                self.assertFalse(calls.exists())

    def test_compose_targets_run_even_when_files_have_the_same_names(self):
        calls = self.home / "calls"
        ssh = self.home / "ssh"
        write(
            ssh,
            '#!/bin/sh\nset -eu\n[ "$1" = -t ]\n[ "$2" = stub ]\n[ "$#" = 3 ]\n'
            'exec sh -c "$3"\n',
        )
        docker = self.home / "docker"
        write(docker, '#!/bin/sh\nprintf "<%s>" "$@" >> "$HOME/calls"\n')
        for program in (ssh, docker):
            program.chmod(0o700)
        (self.remote / "notify").mkdir()
        for action, args, expected in (
            ("up", "--wait", "<compose><up><-d><--wait>"),
            ("down", "", "<compose><down>"),
            ("restart", "notify", "<compose><restart><notify>"),
            ("update", "", "<compose><pull><compose><up><-d>"),
            ("logs", "", "<compose><logs><-f><--tail=200>"),
            (
                "compose",
                'exec notify sh -c \'echo hi\' "a b" "$$HOME"',
                f"<compose><exec><notify><sh><-c><echo hi><a b><{self.home}>",
            ),
        ):
            target = f"{action}.notify"
            with self.subTest(target=target):
                (self.repo / target).touch()
                calls.write_text("")
                self.make(target, "HOST=nas", f"ARGS={args}")
                self.assertEqual(calls.read_text(), expected)

    def komodo_fixture(self):
        config = profile("nas", self.remote).replace(
            "[data.hosts.nas]", '[data.hosts.nas]\nkomodo_stacks = ["notify"]'
        )
        write(
            self.config,
            config
            + """
[data.hosts.nas.komodo]
DATA_DIR = "/srv/komodo/data"
BACKUP_DIR = "/srv/db-dumps/komodo"
PERIPHERY_ROOT_DIRECTORY = "/srv/komodo/agent"
KOMODO_HOST = "http://example.invalid"
DATABASE_PASSWORD = "synthetic-database"
ADMIN_PASSWORD = "synthetic-admin"
JWT_SECRET = "synthetic-signing-secret-for-tests"
""",
        )
        write(
            self.repo / "komodo/compose.yaml",
            (ROOT / "komodo/compose.yaml").read_text(),
        )
        self.render(extra=("komodo/.env", OVERLAY))
        shutil.copytree(self.rendered, self.remote, dirs_exist_ok=True)
        for stack in ("komodo", "notify"):
            shutil.copyfile(
                self.repo / stack / "compose.yaml", self.remote / stack / "compose.yaml"
            )

        ssh, docker = self.home / "ssh", self.home / "docker"
        write(
            ssh,
            '#!/bin/sh\nset -eu\ntouch "$HOME/ssh-called"\n'
            '[ "$1" != -t ] || shift\n[ "$1" = stub ]\nshift\nexec sh -c "$*"\n',
        )
        write(
            docker,
            '#!/bin/sh\nset -eu\n[ "${COMPOSE_PATH_SEPARATOR:-:}" = : ]\n'
            'echo "${PWD##*/} $* ${COMPOSE_FILE:-default}" >> "$HOME/calls"\n',
        )
        for program in (ssh, docker):
            program.chmod(0o700)
        return self.home / "calls"

    def test_komodo_managed_stack_allows_logs_and_ps_but_blocks_changes(self):
        calls = self.komodo_fixture()
        for action in ("up", "down", "restart", "update", "compose"):
            with self.subTest(action=action):
                args = ["ARGS=up -d"] if action == "compose" else []
                result = self.make(f"{action}.notify", "HOST=nas", *args, ok=False)
                self.assertIn("Managed by Komodo", result.stderr)
        self.assertFalse((self.home / "ssh-called").exists())
        self.make("logs.notify", "HOST=nas")
        self.make("ps", "HOST=nas")
        self.assertEqual(
            calls.read_text().splitlines(),
            [
                "notify compose logs -f --tail=200 default",
                "komodo compose ps default",
                "notify compose ps default",
            ],
        )

    def test_deploy_keeps_the_host_only_komodo_config_directory(self):
        self.komodo_fixture()
        write(self.remote / ".homelab-deploy", "homelab-v1\n")
        for args in (("STACK=komodo",), ()):
            for action in ("deploy.diff", "deploy"):
                with self.subTest(args=args, action=action):
                    result = self.make(action, "HOST=nas", *args)
                    self.assertNotIn("cannot delete", result.stdout + result.stderr)
                    self.assertEqual(
                        (self.remote / OVERLAY).read_bytes(),
                        (self.rendered / OVERLAY).read_bytes(),
                    )

    def test_partial_komodo_profile_ignores_shell_project_selection(self):
        calls = self.komodo_fixture()
        for root in (self.repo, self.remote):
            write(root / "beszel/compose.yaml", "services: {}\n")
        write(self.remote / "beszel/.env", "PORT=8090\n")
        self.env.update(
            COMPOSE_FILE="../notify/compose.yaml",
            COMPOSE_PROJECT_NAME="notify",
            COMPOSE_ENV_FILES="../notify/.env",
            COMPOSE_PATH_SEPARATOR=";",
        )
        docker = self.home / "docker"
        write(
            docker,
            docker.read_text().replace(
                "set -eu",
                'set -eu\n[ -z "${COMPOSE_PROJECT_NAME:-}${COMPOSE_ENV_FILES:-}" ]',
            ),
        )
        docker.chmod(0o700)
        self.make("down.beszel", "HOST=nas")
        self.make("restart.notify", "HOST=nas", "KOMODO_BYPASS=1")
        self.assertEqual(
            calls.read_text().splitlines(),
            ["beszel compose down default", "notify compose restart default"],
        )
        # A stale file on disk must not redirect either action. Compose
        # accepts both separators in dotenv assignments.
        for entry in (
            "COMPOSE_PROJECT_NAME=notify",
            "COMPOSE_FILE: ../notify/compose.yaml",
        ):
            with self.subTest(entry=entry):
                write(self.remote / "beszel/.env", entry + "\n")
                result = self.make("down.beszel", "HOST=nas", ok=False)
                self.assertIn("COMPOSE_", result.stderr)
                self.assertEqual(len(calls.read_text().splitlines()), 2)

    def test_komodo_diagnostics_ignore_inherited_project(self):
        calls = self.komodo_fixture()
        self.env["COMPOSE_FILE"] = "../other/compose.yaml"
        self.make("logs.notify", "HOST=nas")
        self.make("ps", "HOST=nas")
        self.assertEqual(
            calls.read_text().splitlines(),
            [
                "notify compose logs -f --tail=200 default",
                "komodo compose ps default",
                "notify compose ps default",
            ],
        )

    def test_komodo_bypass_requires_explicit_command_line_and_warns(self):
        calls = self.komodo_fixture()
        self.env["KOMODO_BYPASS"] = "1"
        self.make("update.notify", "HOST=nas", ok=False)
        del self.env["KOMODO_BYPASS"]
        self.make("update.notify", "HOST=nas", "KOMODO_BYPASS=yes", ok=False)
        self.assertFalse((self.home / "ssh-called").exists())
        result = self.make("update.notify", "HOST=nas", "KOMODO_BYPASS=1")
        self.assertIn("KOMODO_BYPASS", result.stderr)
        self.assertEqual(
            calls.read_text().splitlines(),
            ["notify compose pull default", "notify compose up -d default"],
        )

    def test_maintenance_commands_keep_the_explicit_host_and_service_scope(self):
        calls = self.komodo_fixture()
        write(
            self.config,
            self.config.read_text().replace(
                'komodo_stacks = ["notify"]',
                'komodo_stacks = ["notify", "rtorrent", "miniflux"]',
            )
            + '\n[data.hosts.nas.rtorrent]\nSTATE_DIR = "/srv/rtorrent"\n'
            + '\n[data.hosts.nas.miniflux]\nDATA_DIR = "/srv/postgres"\n',
        )
        for stack in ("rtorrent", "miniflux"):
            for root in (self.repo, self.remote):
                write(
                    root / stack / "compose.yaml",
                    (ROOT / stack / "compose.yaml").read_text(),
                )

        for target, args, expected in (
            ("restart.notify", "", "notify compose restart"),
            ("restart.rtorrent", "", "rtorrent compose restart"),
            (
                "compose.miniflux",
                "stop miniflux db-dump",
                "miniflux compose stop miniflux db-dump",
            ),
            ("compose.miniflux", "stop db", "miniflux compose stop db"),
            (
                "up.miniflux",
                "--no-deps --wait db",
                "miniflux compose up -d --no-deps --wait db",
            ),
            (
                "up.miniflux",
                "--no-deps miniflux db-dump",
                "miniflux compose up -d --no-deps miniflux db-dump",
            ),
        ):
            with self.subTest(target=target, args=args):
                calls.write_text("")
                command = (target, "HOST=nas", f"ARGS={args}")
                refused = self.make(*command, ok=False)
                self.assertIn("Managed by Komodo", refused.stderr)
                self.assertEqual(calls.read_text(), "")
                result = self.make(*command, "KOMODO_BYPASS=1")
                self.assertIn("KOMODO_BYPASS", result.stderr)
                self.assertEqual(calls.read_text(), expected + " default\n")

    def test_komodo_registration_checks_arguments_and_selection_before_ssh(self):
        self.komodo_fixture()
        goals = ("komodo.plan", "komodo.import", "komodo.images")
        for goal in goals:
            for args in (
                ("DEPLOY_HOST=stub", f"DEPLOY_PATH={self.remote}"),
                ("HOST=nas", "STACK=notify"),
                ("HOST=nas", "ARGS=config"),
            ):
                with self.subTest(goal=goal, args=args):
                    result = self.make(goal, *args, ok=False)
                    self.assertIn("HOST", result.stderr)
        write(
            self.config,
            self.config.read_text().replace(
                'komodo_stacks = ["notify"]', "komodo_stacks = []"
            ),
        )
        for goal in goals:
            with self.subTest(goal=goal):
                result = self.make(goal, "HOST=nas", ok=False)
                self.assertIn("komodo_stacks", result.stderr)
        self.assertFalse((self.home / "ssh-called").exists())

    def test_komodo_images_reaches_inventory_without_bypassing_runtime_guard(self):
        calls = self.komodo_fixture()
        config = self.config.read_text().replace(
            'komodo_stacks = ["notify"]',
            'komodo_stacks = ["notify", "gatus"]\nkomodo_images = { repo = "example/homelab", stacks = ["gatus"] }',
        )
        write(
            self.config,
            config
            + """
[data.hosts.nas.gatus]
DATA_DIR = "/srv/gatus"
[data.hosts.nas.gatus_monitor]
external = []
[[data.hosts.nas.gatus_monitor.endpoints]]
name = "notify"
group = "apps"
url = "http://notify:8000"
""",
        )
        write(
            self.repo / "gatus/compose.yaml", (ROOT / "gatus/compose.yaml").read_text()
        )
        self.render(
            extra=("komodo/.env", OVERLAY, "gatus/.env", "gatus/config/config.yaml")
        )
        blocked = self.make("up.gatus", "HOST=nas", ok=False)
        self.assertIn("Managed by Komodo", blocked.stderr)
        self.assertFalse(calls.exists())
        # The fake host lists no containers. Registration must reach that check.
        result = self.make("komodo.images", "HOST=nas", ok=False)
        self.assertIn("Komodo SSH check failed", result.stderr)
        self.assertIn("ps -aq", calls.read_text())
        self.assertNotIn("KOMODO_BYPASS", result.stderr)

    def test_komodo_commands_use_verified_overlay_for_pull_and_start(self):
        calls = self.komodo_fixture()
        self.env["COMPOSE_FILE"] = "unexpected.yaml"
        self.env["COMPOSE_PATH_SEPARATOR"] = ";"
        self.make("up.komodo", "HOST=nas")
        self.make("update.komodo", "HOST=nas")
        self.make("compose.komodo", "HOST=nas", "ARGS=config")
        self.assertEqual(
            calls.read_text().splitlines(),
            [
                f"komodo compose {command} compose.yaml:config/stacks.yaml"
                for command in ("up -d", "pull", "up -d", "config")
            ],
        )

    def test_komodo_rejects_stale_overlay_or_redirected_mount_before_docker(self):
        calls = self.komodo_fixture()
        local, deployed = self.rendered / OVERLAY, self.remote / OVERLAY
        original = local.read_text()
        for path in (local, deployed):
            for change in ("modified", "missing"):
                with self.subTest(path=path, change=change):
                    if change == "modified":
                        write(path, original + "# changed\n")
                    else:
                        path.unlink()
                    result = self.make("update.komodo", "HOST=nas", ok=False)
                    if path == local:
                        self.assertIn("Profile differs", result.stderr)
                        self.assertFalse((self.home / "ssh-called").exists())
                    else:
                        self.assertIn("overlay", result.stderr)
                    write(path, original)
        # Matching bytes cannot authorize a link to another profile.
        deployed.unlink()
        deployed.symlink_to(local)
        result = self.make("compose.komodo", "HOST=nas", "ARGS=config", ok=False)
        self.assertIn("overlay", result.stderr)
        deployed.unlink()
        write(deployed, original)
        mount = self.remote / "notify"
        other = self.home / "elsewhere"
        mount.rename(other)
        mount.symlink_to(other, target_is_directory=True)
        result = self.make("up.komodo", "HOST=nas", ok=False)
        self.assertIn("mount", result.stderr)
        self.assertFalse(calls.exists())

    def test_managed_komodo_uses_only_deployed_settings(self):
        stack = self.remote / "komodo"
        compose = (ROOT / "komodo/compose.yaml").read_text()
        write(self.repo / "komodo/compose.yaml", compose)
        write(stack / "compose.yaml", compose)
        write(
            stack / ".env", "# COMPOSE_FILE\nPORT=9120\nADMIN_PASSWORD=COMPOSE_FILE\n"
        )
        write(self.remote / ENV, "PORT=8000\n")
        # Simulate conflicting variables in the server login shell, including
        # every interpolated setting so new Compose fields are covered too.
        names = sorted(set(re.findall(r"\$\{(\w+)", compose)))
        names += ["COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "COMPOSE_ENV_FILES"]
        ssh, docker = self.home / "ssh", self.home / "docker"
        write(
            ssh,
            '#!/bin/sh\nset -eu\n[ "$1" != -t ] || shift\n'
            '[ "$1" = stub ]\nshift\nexport DOCKER_HOST=unix:///test\n'
            + "".join(f"export {name}=from-ssh\n" for name in names)
            + 'exec sh -c "$*"\n',
        )
        write(
            docker,
            '#!/bin/sh\nset -eu\n[ "$DOCKER_HOST" = unix:///test ]\n'
            'mode=clean\nif env | grep -q "=from-ssh$"; then mode=inherited; fi\n'
            'echo "$mode ${PWD##*/} $*" >> "$HOME/calls"\n',
        )
        for program in (ssh, docker):
            program.chmod(0o700)
        calls = self.home / "calls"
        self.make("compose.komodo", "HOST=nas", "ARGS=config")
        self.make("update.komodo", "HOST=nas")
        self.make("ps", "HOST=nas")
        self.make(
            "compose.komodo",
            "DEPLOY_HOST=stub",
            f"DEPLOY_PATH={self.remote}",
            "ARGS=ps",
        )
        self.assertEqual(
            calls.read_text().splitlines(),
            [
                "clean komodo compose config",
                "clean komodo compose pull",
                "clean komodo compose up -d",
                "clean komodo compose ps",
                "inherited notify compose ps",
                "inherited komodo compose ps",
            ],
        )
        calls.unlink()
        override = stack / "compose.override.yaml"
        write(override, "services: {}")
        self.make("up.komodo", "HOST=nas", ok=False)
        override.unlink()
        for directive in (
            "export COMPOSE_FILE=../notify/compose.yaml",
            "\ufeffCOMPOSE_PROJECT_NAME=test",
        ):
            write(stack / ".env", directive + "\n")
            self.make("up.komodo", "HOST=nas", ok=False)
        self.assertFalse(calls.exists())
        self.make("ps", "HOST=nas", ok=False)
        self.assertEqual(calls.read_text(), "inherited notify compose ps\n")

    def test_ps_skips_unconfigured_stacks_before_calling_compose(self):
        for stack in ("komodo", "rtorrent"):
            write(self.repo / stack / "compose.yaml", "services: {}")
        # One stack has been deployed without credentials, one is absent.
        write(self.remote / "komodo/compose.yaml", "services: {}")
        write(self.remote / ENV, "PORT=8000")
        docker = self.home / "docker"
        write(docker, '#!/bin/sh\necho "${PWD##*/} $*" >> "$HOME/calls"\n')
        docker.chmod(0o700)
        for args in (["HOST=nas"], ["DEPLOY_HOST=stub", f"DEPLOY_PATH={self.remote}"]):
            with self.subTest(args=args):
                result = subprocess.run(
                    ["make", "ps", *args],
                    cwd=self.repo,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("== komodo (not configured)", result.stdout)
                self.assertIn("== rtorrent (not configured)", result.stdout)
                self.assertEqual(
                    (self.home / "calls").read_text(), "notify compose ps\n"
                )
                (self.home / "calls").unlink()
        # A later unconfigured stack must not mask a real Compose error.
        docker.write_text("#!/bin/sh\nexit 1\n")
        self.make("ps", "HOST=nas", ok=False)

    def test_standalone_pull_and_seed_use_the_explicit_pull_directory(self):
        target = ("DEPLOY_HOST=stub", f"DEPLOY_PATH={self.remote}")
        base = self.home / "other checkout"
        token = "cloud-sync/config/rclone.conf"
        write(self.repo / "cloud-sync/compose.yaml", "services: {}")
        write(self.repo / ENV, "local")
        write(self.remote / ENV, "live")
        write(self.repo / token, "wrong")
        write(base / token, "selected")
        self.make("secrets.pull", *target, "PULL_DIR=", ok=False)
        self.make("secrets.pull", *target, f"PULL_DIR={base}")
        self.assertEqual((self.repo / ENV).read_text(), "local")
        self.assertEqual((base / ENV).read_text(), "live")
        self.make("secrets.seed-rclone", *target, f"PULL_DIR={base}")
        self.assertEqual((self.remote / token).read_text(), "selected")

    def test_pulled_directory_replaced_during_ssh_is_not_used(self):
        other = self.home / "other"
        token = "cloud-sync/config/rclone.conf"
        write(other / token, "unrelated")
        (other / token).chmod(0o644)
        write(self.remote / ENV, "live")
        self.pulled.parent.mkdir(parents=True)
        ssh = self.home / "ssh"
        ssh.write_text(
            ssh.read_text().replace(
                '"set -eu"*) ;;',
                '"set -eu"*) ln -s "$HOME/other" "$XDG_STATE_HOME/homelab/hosts/nas/pulled" ;;',
            )
        )
        for goal in ("secrets.seed-rclone", "secrets.pull"):
            with self.subTest(goal=goal):
                self.make(goal, "HOST=nas", ok=False)
                self.assertTrue(self.pulled.is_symlink())
                self.assertFalse((other / ENV).exists())
                self.assertFalse((self.remote / token).exists())
                self.assertEqual(stat.S_IMODE((other / token).stat().st_mode), 0o644)
                self.pulled.unlink()

    def test_pull_is_separate_from_render_and_checkout(self):
        self.render()
        for name in (ENV, CHANNELS):
            write(self.remote / name, "live")
        self.make("secrets.pull", "HOST=nas", "STACK=notify")
        for name in (ENV, CHANNELS):
            self.assertEqual((self.pulled / name).read_text(), "live")
            self.assertEqual(stat.S_IMODE((self.pulled / name).stat().st_mode), 0o600)
            self.assertNotEqual((self.rendered / name).read_text(), "live")
            self.assertFalse((self.repo / name).exists())

    def test_pull_cannot_be_redirected_into_the_render(self):
        self.render()
        write(self.remote / ENV, "live")
        self.pulled.parent.mkdir(parents=True)
        self.pulled.symlink_to(self.rendered)
        self.make("secrets.pull", "HOST=nas", ok=False)
        self.assertIn("PORT=8000", (self.rendered / ENV).read_text())

    def test_local_xdg_paths_are_verified_before_transfers(self):
        del self.env["XDG_CONFIG_HOME"], self.env["XDG_STATE_HOME"]
        self.legacy = self.home / ".config/homelab"
        self.render()
        write(
            self.repo / "local.mk",
            "XDG_CONFIG_HOME := $(HOME)/xdg\nXDG_STATE_HOME := $(HOME)/state\n",
        )
        write(self.rendered / ENV, "stale")
        write(self.rendered / CHANNELS, "stale")
        result = self.make("secrets.push", "HOST=nas", ok=False)
        self.assertIn("Profile differs", result.stderr)
        self.assertFalse((self.remote / ENV).exists())
        self.pulled.parent.mkdir(parents=True)
        self.pulled.symlink_to(self.rendered)
        write(self.remote / ENV, "live")
        result = self.make("secrets.pull", "HOST=nas", ok=False)
        self.assertIn("Refusing a symlink", result.stderr)
        self.assertEqual((self.rendered / ENV).read_text(), "stale")

    def test_private_profile_inside_checkout_prevents_deploy(self):
        config = self.repo / "settings/private.toml"
        write(config, self.config.read_text())
        self.make("deploy", "HOST=nas", f"HOMELAB_CONFIG={config}", ok=False)
        self.assertFalse((self.remote / "settings").exists())
