"""Profile rendering with an isolated home, fake password store and no deployment."""

import base64
import json
import os
import runpy
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/profile.py"
EXAMPLE = ROOT / "chezmoi.example.toml"
TARGET = '[data.hosts.nas]\ndeploy_host="example"\ndeploy_path="/srv/example"\n'


class ProfileConfigTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = self.home / "chezmoi.toml"
        self.config.write_bytes(EXAMPLE.read_bytes())
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.home) + os.pathsep + os.environ["PATH"],
        }
        self.reader("passp", "echo 'https://example.invalid/synthetic-token'")
        self.reader("pass", "exit 1")

    def reader(self, name, body):
        path = self.home / name
        path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        path.chmod(0o700)

    def cli(self, action="check", *stacks, host="nas", ok=True):
        result = subprocess.run(
            ["python3", "-IB", SCRIPT, action, host, self.config, *stacks],
            env=self.env,
            cwd=self.home,
            capture_output=True,
            text=True,
        )
        self.assertNotIn("synthetic-token", result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def test_managed_stacks_match_profile_templates_and_have_compose_files(self):
        stacks = runpy.run_path(str(SCRIPT))["STACKS"]
        templates = (ROOT / "chezmoi").glob("*/private_dot_env.tmpl")
        self.assertCountEqual(stacks, [path.parent.name for path in templates])
        self.assertEqual(len({name.replace("-", "_") for name in stacks}), len(stacks))
        for stack in stacks:
            with self.subTest(stack=stack):
                self.assertTrue((ROOT / stack / "compose.yaml").is_file())

    def test_direct_dump_without_the_managed_stack_list_fails_closed(self):
        for data in ({"homelab": {}}, {"homelab": {}, "stackNames": []}):
            output = subprocess.run(
                [
                    "chezmoi",
                    "--source",
                    ROOT / "chezmoi",
                    "--destination",
                    self.home / "missing",
                    "--override-data",
                    json.dumps(data),
                    "dump",
                    "-f",
                    "json",
                    "-i",
                    "files",
                ],
                cwd=self.home,
                env=self.env,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(output.returncode, 0)
            self.assertIn("Missing stackNames", output.stderr)

    def test_profile_filters_follow_remote_names_and_can_clear_rules(self):
        module = runpy.run_path(str(SCRIPT))
        cloud = {"DATA_DIR": "/srv/current", "HISTORY_DIR": "/srv/old"}
        settings = {"cloud_sync": cloud, "deploy_path": "/srv/deploy"}
        destination = self.home / "new"

        def render(filters):
            values = settings | {"cloud_sync_filters": filters}
            module["validate"](values)
            with patch.dict(os.environ, self.env, clear=True):
                return module["render"](values, destination, self.home)

        self.assertEqual(list(render({})), ["cloud-sync/.env"])
        self.assertIn("cloud-sync/config/gdrive.filter", render({"gdrive": []}))
        cloud["REMOTES"] = "yandex dot_photos"
        rules = ["- /A folder/**", "+ /{{literal}}"]
        files = render({"yandex": rules, "dot_photos": []})
        self.assertCountEqual(
            files,
            [
                "cloud-sync/.env",
                "cloud-sync/config/yandex.filter",
                "cloud-sync/config/dot_photos.filter",
            ],
        )
        for name, expected in (("yandex", rules), ("dot_photos", [])):
            item = files[f"cloud-sync/config/{name}.filter"]
            self.assertEqual(item["perm"], 0o600)
            self.assertEqual(item["contents"].splitlines()[1:], expected)
        self.assertFalse(destination.exists())
        for remotes, filters in (
            ("yandex", {"gdrive": []}),
            ("yandex", {"yandex": "- /*"}),
            ("yandex", {"yandex": [123]}),
            ("yandex", {"yandex": ["- /a\n+ /b"]}),
            ("../other", {"../other": []}),
            ("disk DISK", {"disk": []}),
            ("yandex", []),
        ):
            cloud["REMOTES"] = remotes
            with (
                self.subTest(remotes=remotes, filters=filters),
                self.assertRaisesRegex(SystemExit, "cloud_sync_filters"),
            ):
                render(filters)

    def test_extra_mount_validation_is_independent_of_komodo(self):
        module = runpy.run_path(str(SCRIPT))
        profile = module["profile"](EXAMPLE, "nas")
        for key, invalid in (
            (
                "beszel_extra_fs",
                [
                    {"disk": "./relative"},
                    {"disk": "/foo/../data"},
                    {"../disk": "/media"},
                    {"": "/media"},
                    {"$USER": "/media"},
                ],
            ),
            (
                "backrest_mounts",
                [
                    {"relative": "/target"},
                    {"/source": "./target"},
                    {"/source": "/userdata/appdata/"},
                    {"/source": "/repos/local"},
                    {"/source": "/repos/local/data"},
                    {"/source": "/data/config.json"},
                    {"/source": "/cache/restic"},
                    {"/source": "/seed/config.json"},
                    {"/source": "/run/quiesce/control.sock"},
                    {"/source": "/opt/quiesce/quiesce"},
                    {"/source": "/var/lib/backup-hooks/appdata.ticket"},
                    {"/first": "/data2", "/second": "/data2/"},
                ],
            ),
        ):
            for value in invalid:
                for managed in (True, False):
                    settings = profile | {key: value}
                    if not managed:
                        settings.pop("komodo")
                    with (
                        self.subTest(key=key, value=value, managed=managed),
                        self.assertRaisesRegex(SystemExit, key),
                    ):
                        module["validate_storage"](settings)

    def test_beszel_labels_and_backrest_mounts_survive_compose(self):
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](EXAMPLE, "nas")
        settings["beszel_extra_fs"] = {"disk1": "/disk", "disk #1": "/media/family #1"}
        module["validate"](settings)
        with patch.dict(os.environ, self.env, clear=True):
            files = module["render"](settings, self.home, self.home)
        for stack, service in (("beszel", "beszel-agent"), ("backrest", "backrest")):
            cfg = self.compose_config(
                stack,
                files[f"{stack}/.env"]["contents"],
                overlay=files[f"{stack}/compose.override.yaml"]["contents"],
            )
            volumes = {v["target"]: v for v in cfg["services"][service]["volumes"]}
            if stack == "beszel":
                sources = {
                    f"/extra-filesystems/{label}": path
                    for label, path in settings["beszel_extra_fs"].items()
                }
            else:
                sources = {
                    target: source
                    for source, target in settings["backrest_mounts"].items()
                }
                sources.update(
                    {
                        "/data": "/srv/appdata/backrest",
                        "/cache": "/srv/appdata/backrest/cache",
                        "/repos/local": "/srv/backups/restic",
                        "/userdata/appdata": "/srv/appdata",
                    }
                )
            for target, path in sources.items():
                with self.subTest(stack=stack, target=target):
                    mount = volumes[target]
                    self.assertEqual(mount["type"], "bind")
                    self.assertEqual(mount["source"], path)
                    self.assertIs(mount["bind"]["create_host_path"], False)
                    self.assertIs(
                        mount.get("read_only", False),
                        target not in ("/data", "/cache", "/repos/local"),
                    )

    def admin_reader(self):
        digest = base64.b64encode(b"$2b$12$" + b"A" * 53).decode()
        self.reader(
            "passp",
            'if [ "$2" = "service/backrest/nas:9898" ]; then\n'
            f"  printf '%s\\n' 'admin-secret' 'login: admin' 'passwordBcrypt: {digest}'\n"
            "else\n  echo 'https://example.invalid/synthetic-token'\nfi",
        )
        return digest

    def test_host_admin_only_sends_bcrypt_to_the_seed(self):
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](self.config, "nas")
        settings["backrest_seed"]["admin_entry"] = "service/backrest/nas:9898"
        digest = self.admin_reader()
        with patch.dict(os.environ, self.env, clear=True):
            result = module["render"](settings, self.home, self.home)
        auth = json.loads(result["backrest/config/config.json"]["contents"])["auth"]
        self.assertEqual(
            auth,
            {"disabled": False, "users": [{"name": "admin", "passwordBcrypt": digest}]},
        )
        self.assertNotIn("admin-secret", str(result))
        self.config.write_text(
            EXAMPLE.read_text().replace(
                "[data.defaults]",
                '[data.defaults]\n[data.defaults.backrest_seed]\nadmin_entry = "shared"',
            )
        )
        with self.assertRaisesRegex(SystemExit, "admin_entry"):
            module["profile"](self.config, "nas")

    def test_backrest_credentials_reject_invalid_entries_without_disclosure(self):
        auth = runpy.run_path(str(ROOT / "scripts/backrest_auth.py"))
        with patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(auth["curl_header"](), "")
            os.environ["BACKREST_ADMIN_ENTRY"] = "service/backrest/nas:9898"
            digest = self.admin_reader()
            value = base64.b64encode(b"admin:admin-secret").decode()
            self.assertEqual(auth["curl_header"](), f"Authorization: Basic {value}\n")
            for login, encoded in (
                ("other", digest),
                ("admin", "!!"),
                ("admin", "cGxhaW4="),
            ):
                self.reader(
                    "passp",
                    f"echo 'admin-secret\nlogin: {login}\npasswordBcrypt: {encoded}'",
                )
                with self.subTest(login=login), self.assertRaises(SystemExit) as caught:
                    auth["curl_header"]()
                self.assertNotIn("admin-secret", str(caught.exception))
            for name in ("", "--help", "../entry", "/tmp/file"):
                with (
                    self.subTest(name=name),
                    self.assertRaisesRegex(SystemExit, "admin_entry"),
                ):
                    auth["credentials"](name)

    def test_backrest_admin_uses_the_same_store_as_the_passp_template(self):
        auth = runpy.run_path(str(ROOT / "scripts/backrest_auth.py"))
        digest = self.admin_reader()
        entry = "service/backrest/nas:9898"
        # Restrict lookups to these two fake executables, then remove passp.
        isolated = {"HOME": str(self.home), "PATH": str(self.home)}
        with patch.dict(os.environ, isolated, clear=True):
            for reader in ("passp", "pass"):
                if reader == "pass":
                    (self.home / "passp").replace(self.home / "pass")
                for store in (None, "", "/custom"):
                    if store is not None:
                        os.environ["PASSWORD_STORE_DIR"] = store
                    else:
                        os.environ.pop("PASSWORD_STORE_DIR", None)
                    with (
                        self.subTest(reader=reader, store=store),
                        patch("subprocess.run", wraps=subprocess.run) as run,
                    ):
                        self.assertEqual(auth["credentials"](entry)[1], digest)
                        self.assertEqual(
                            run.call_args.args[0][0], str(self.home / reader)
                        )
                        env = run.call_args.kwargs["env"]
                        expected = store
                        if reader == "pass" and not store:
                            expected = str(self.home / "sync/pass")
                        self.assertEqual(env.get("PASSWORD_STORE_DIR"), expected)

    def test_komodo_backups_require_explicit_host_consent_and_follow_storage(self):
        module = runpy.run_path(str(SCRIPT))
        self.config.write_text(
            EXAMPLE.read_text().replace(
                "[data.defaults]", "[data.defaults]\nbackrest_komodo = true"
            )
        )
        settings = module["profile"](self.config, "nas")
        self.assertNotIn("backrest_komodo", settings)
        settings["backrest_komodo"] = True
        settings["komodo"].update(DATA_DIR="/ssd/manager", BACKUP_DIR="/hdd/exports")
        with self.assertRaisesRegex(SystemExit, "admin_entry"):
            module["validate"](settings)
        settings["backrest_seed"]["admin_entry"] = "service/backrest/nas:9898"
        self.admin_reader()
        module["validate"](settings)
        with patch.dict(os.environ, self.env, clear=True):
            output = module["render"](settings, self.home, self.home)
        service = self.compose_config(
            "backrest",
            output["backrest/.env"]["contents"],
            overlay=output["backrest/compose.override.yaml"]["contents"],
        )["services"]["backrest"]
        added = {
            v["source"]: v["target"]
            for v in service["volumes"]
            if v.get("read_only")
            and not v.get("bind", {}).get("create_host_path", True)
            and v["target"].startswith("/userdata/komodo/")
        }
        self.assertEqual(
            added,
            {
                "/ssd/manager/agent-keys": "/userdata/komodo/agent-keys",
                "/hdd/exports": "/userdata/komodo/dumps",
            },
        )
        seed = json.loads(output["backrest/config/config.json"]["contents"])
        self.assertEqual(
            seed["plans"][0]["paths"],
            [
                "/userdata/appdata",
                "/data/config.json",
                "/userdata/komodo/dumps",
                "/userdata/komodo/agent-keys/periphery.key",
            ],
        )
        self.assertEqual(
            seed["plans"][1]["paths"], ["/userdata/cloud", "/userdata/cloud-history"]
        )
        self.assertNotIn("/ssd/manager/agent-keys", settings["backrest_mounts"])
        for change in (
            {"backrest_komodo": "false"},
            {"backrest_mounts": {"/other": "/userdata/komodo"}},
            {
                "backrest_mounts": {
                    "/other": "/userdata/komodo/agent-keys/periphery.key"
                }
            },
            {"backrest_mounts": {"/ssd/manager": "/userdata/all"}},
            {"backrest_mounts": {"/ssd/manager/core-keys": "/userdata/keys"}},
        ):
            with self.subTest(change=change), self.assertRaises(SystemExit):
                module["validate"](settings | change)
        settings.pop("komodo")
        with self.assertRaisesRegex(SystemExit, "backrest_komodo"):
            module["validate"](settings)

    def test_backrest_initialization_requires_explicit_host_consent(self):
        module = runpy.run_path(str(SCRIPT))
        header = "[data.hosts.nas.backrest_seed]"
        text = EXAMPLE.read_text()
        for flag, expected in (
            ("", False),
            ("false", False),
            ("true", True),
            ('"yes"', None),
        ):
            with self.subTest(flag=flag):
                value = text.replace(
                    "[data.defaults]",
                    "[data.defaults]\n[data.defaults.backrest_seed]\nauto_initialize = true",
                )
                if flag:
                    value = value.replace(
                        header, header + "\nauto_initialize = " + flag
                    )
                self.config.write_text(value)
                settings = module["profile"](self.config, "nas")
                if expected is None:
                    with self.assertRaisesRegex(SystemExit, "auto_initialize"):
                        module["validate"](settings)
                    continue
                module["validate"](settings)
                with patch.dict(os.environ, self.env, clear=True):
                    files = module["render"](settings, self.home, self.home)
                seed = json.loads(files["backrest/config/config.json"]["contents"])
                self.assertIs(seed["repos"][0]["autoInitialize"], expected)

    def test_example_with_shared_defaults_and_private_previews(self):
        self.assertIn("14 private files", self.cli().stdout)
        status = self.cli("status").stdout.splitlines()
        self.assertEqual(len(status), 14)
        self.assertIn("komodo/.env", status)
        self.assertIn("rtorrent/.env", status)
        self.assertIn("missing", self.cli("diff").stdout)
        self.cli("verify", ok=False)
        self.assertFalse((self.home / ".config/homelab").exists())
        self.assertFalse((self.home / ".local/state/homelab").exists())

    def test_standalone_transfer_check_needs_no_deployment_environment(self):
        self.assertEqual(self.cli("transfer").stdout, "")

    def test_files_keeps_full_render_in_memory_and_prints_only_selected_names(self):
        self.config.write_text(
            EXAMPLE.read_text().replace(
                "[data.hosts.nas]", '[data.hosts.nas]\nkomodo_stacks = ["notify"]'
            )
        )
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](self.config, "nas")
        self.env.update(
            DEPLOY_HOST=settings["deploy_host"], DEPLOY_PATH=settings["deploy_path"]
        )
        destination = self.home / ".config/homelab/hosts/nas"
        with patch.dict(os.environ, self.env, clear=True):
            expected = module["render"](settings, destination, self.home)
            for name, info in expected.items():
                path = destination / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(info["contents"])
                path.chmod(info["perm"])
            base, files, snapshot = module["run"]("files", "nas", self.config, "komodo")
        self.assertEqual(base, destination)
        self.assertEqual(files, ["komodo/.env", "komodo/config/stacks.yaml"])
        self.assertEqual(snapshot, expected)
        self.assertEqual(self.cli("files", "komodo").stdout.splitlines(), files)

    def test_pass_without_desktop_tools(self):
        # Restrict command lookup to this fixture, including on machines that have passp.
        for command in ("python3", "chezmoi", "sh", "head"):
            (self.home / command).symlink_to(shutil.which(command))
        (self.home / "passp").unlink()
        self.env["PATH"] = str(self.home)
        self.reader(
            "pass",
            'test "$PASSWORD_STORE_DIR" = "$HOME/sync/pass"\n'
            'test "$1" = show\necho https://example.invalid/synthetic-token',
        )
        self.cli()

    def test_secret_failures_and_partial_output_are_private(self):
        for body in ("exit 1", "echo synthetic-token; exit 1", "echo", "echo MISSING"):
            with self.subTest(body=body):
                self.reader("passp", body)
                self.cli(ok=False)

    def test_required_mounts_reject_missing_and_empty_paths(self):
        example = EXAMPLE.read_text()
        for section, keys in {
            "backrest": ("DATA_DIR", "CACHE_DIR", "REPO_DIR"),
            "beszel": ("DATA_DIR",),
            "cloud_sync": ("DATA_DIR", "HISTORY_DIR"),
            "gatus": ("DATA_DIR",),
            "komodo": (
                "DATA_DIR",
                "BACKUP_DIR",
                "PERIPHERY_ROOT_DIRECTORY",
                "DATABASE_PASSWORD",
                "ADMIN_PASSWORD",
                "JWT_SECRET",
                "KOMODO_HOST",
            ),
        }.items():
            before, header, rest = example.partition(f"[data.hosts.nas.{section}]")
            for key in keys:
                line = next(s for s in rest.splitlines() if s.startswith(key + " ="))
                for replacement in ("", f'{key} = ""'):
                    with self.subTest(
                        section=section, key=key, replacement=replacement
                    ):
                        self.config.write_text(
                            before + header + rest.replace(line, replacement, 1)
                        )
                        error = self.cli(ok=False).stderr
                        stack = section.replace("_", "-")
                        self.assertIn(f"Missing {stack} setting {key}", error)

    def test_komodo_stacks_require_explicit_host_opt_in(self):
        module = runpy.run_path(str(SCRIPT))
        example = EXAMPLE.read_text().replace(
            "[data.defaults]", '[data.defaults]\nkomodo_stacks = ["backrest"]'
        )
        for choice in ("", "komodo_stacks = []"):
            with self.subTest(choice=choice):
                self.config.write_text(
                    example.replace("[data.hosts.nas]", f"[data.hosts.nas]\n{choice}")
                )
                settings = module["profile"](self.config, "nas")
                self.assertEqual(module["komodo_stacks"](settings), ())
                self.assertNotIn("komodo/config/stacks.yaml", self.cli("status").stdout)

        self.config.write_text(
            example.replace(
                "[data.hosts.nas]",
                '[data.hosts.nas]\nkomodo_stacks = ["notify", "cloud-sync"]',
            )
        )
        settings = module["profile"](self.config, "nas")
        self.assertEqual(module["komodo_stacks"](settings), ("notify", "cloud-sync"))
        overlay = self.render_yaml("komodo/config/private_stacks.yaml.tmpl", settings)
        mounts = overlay["services"]["periphery"]["volumes"]
        self.assertEqual(
            [v["source"] for v in mounts],
            [settings["deploy_path"] + "/" + s for s in ("notify", "cloud-sync")],
        )
        self.assertTrue(all(v["read_only"] for v in mounts))

    def test_image_selection_is_per_host_and_limited_to_supported_managed_stacks(self):
        module = runpy.run_path(str(SCRIPT))
        example = (
            EXAMPLE.read_text()
            .replace(
                "[data.defaults]",
                '[data.defaults]\nkomodo_images = { repo = "other/project", stacks = ["gatus"] }',
            )
            .replace(
                "[data.hosts.nas]",
                '[data.hosts.nas]\nkomodo_stacks = ["notify", "gatus", "cloud-sync", "beszel", "miniflux", "rtorrent"]',
            )
        )
        self.config.write_text(example)
        settings = module["profile"](self.config, "nas")
        self.assertNotIn("komodo_images", settings)
        check = module["komodo_stacks"]
        sources = module["image_sources"]
        self.assertEqual(sources(settings), {})
        repo = "example/homelab"
        policy = {
            "repo": repo,
            "stacks": ["cloud-sync", "notify", "beszel", "miniflux", "rtorrent"],
        }
        self.assertEqual(
            sources(settings | {"komodo_images": policy}),
            {
                "cloud-sync": repo,
                "notify": repo,
                "beszel": repo,
                "miniflux": repo,
                "rtorrent": repo,
            },
        )
        for invalid in (
            False,
            {},
            [],
            {"repo": repo},
            {"stacks": ["notify"]},
            policy | {"extra": "value"},
            *(
                policy | {"repo": v}
                for v in (
                    "",
                    "user",
                    "u/r;id",
                    "u/../r",
                    "u/r\n",
                    "$(id)/r",
                    "u/--branch",
                    1,
                    [],
                )
            ),
            *(
                policy | {"stacks": v}
                for v in (
                    [],
                    "notify",
                    ["notify", "notify"],
                    ["beszel-agent"],
                    ["db-dump"],
                    ["rutorrent"],
                    ["backrest"],
                    [[]],
                )
            ),
        ):
            with (
                self.subTest(value=invalid),
                self.assertRaisesRegex(SystemExit, "komodo_images"),
            ):
                check(settings | {"komodo_images": invalid})
        with self.assertRaisesRegex(SystemExit, "komodo_images"):
            check(settings | {"komodo_stacks": ["notify"], "komodo_images": policy})
        self.config.write_text(
            example.replace(
                "[data.hosts.nas]",
                '[data.hosts.nas]\nkomodo_images = { stacks = ["gatus"] }',
            )
        )
        with self.assertRaisesRegex(SystemExit, "komodo_images"):
            check(module["profile"](self.config, "nas"))

    def test_komodo_stacks_reject_invalid_inactive_or_self_selection(self):
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](self.config, "nas")
        for stacks in (
            "notify",
            False,
            {},
            [None],
            [[]],
            ["unknown"],
            ["../notify"],
            ["cloud_sync"],
            ["notify", "notify"],
            ["komodo"],
            ["beszel"],
            ["miniflux"],
            ["rtorrent"],
        ):
            with (
                self.subTest(stacks=stacks),
                self.assertRaisesRegex(SystemExit, "komodo_stacks"),
            ):
                module["validate"](settings | {"komodo_stacks": stacks})
        for disabled in ("notify", "komodo"):
            profile = settings | {"komodo_stacks": ["notify"]}
            del profile[disabled]
            with (
                self.subTest(disabled=disabled),
                self.assertRaisesRegex(SystemExit, "komodo_stacks"),
            ):
                module["validate"](profile)

    def test_komodo_stacks_require_canonical_non_system_deployment_paths(self):
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](self.config, "nas") | {"komodo_stacks": ["notify"]}
        for path in (
            "/",
            "srv/local",
            "//srv/local",
            "/srv//local",
            "/srv/local/",
            "/srv/./local",
            "/srv/../local",
            "/srv/a b",
            "/srv/a:b",
            "/srv/é",
            "/config/keys",
            "/config/keys/private",
            "/run/docker.sock",
            "/var/run/docker.sock",
            "/etc",
            "/proc/self",
            "/sys",
            "/usr/bin",
            "/var/lib/docker/volumes",
        ):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(SystemExit, "deploy_path"),
            ):
                module["komodo_stacks"](settings | {"deploy_path": path})
        for path in ("/mnt/user/Homelab_2.0-test", "/opt/apps", "/var/lib/homelab"):
            with self.subTest(path=path):
                module["validate"](settings | {"deploy_path": path})

    def test_komodo_directories_are_separate(self):
        example = EXAMPLE.read_text()
        for value in (
            "/",
            "relative",
            "/srv/../data",
            "/srv/appdata/komodo",
            "/srv/appdata/homelab/db",
            "/srv/komodo",
        ):
            with self.subTest(value=value):
                self.config.write_text(example.replace("/srv/komodo/data", value))
                self.assertIn("komodo", self.cli(ok=False).stderr.lower())
        self.config.write_text(
            example.replace(
                'deploy_path = "/srv/appdata/homelab"',
                'deploy_path = "//srv/komodo/agent/deploy"',
            )
        )
        self.assertIn("komodo", self.cli(ok=False).stderr.lower())

    def test_komodo_backups_stay_out_of_runtime_and_deployment_directories(self):
        module = runpy.run_path(str(SCRIPT))
        komodo = module["profile"](self.config, "nas")["komodo"]
        deploy = "/srv/deploy/homelab"
        for root in (komodo["DATA_DIR"], komodo["PERIPHERY_ROOT_DIRECTORY"], deploy):
            for path in (root, f"{root}/backups", str(Path(root).parent)):
                with (
                    self.subTest(path=path),
                    self.assertRaisesRegex(SystemExit, "BACKUP_DIR"),
                ):
                    module["validate_storage"](
                        {"deploy_path": deploy, "komodo": komodo | {"BACKUP_DIR": path}}
                    )

    def test_komodo_stays_out_of_service_data_and_extra_backrest_mounts(self):
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](self.config, "nas")
        settings["backrest_mounts"]["/other/exports"] = "/userdata/appdata/exports"
        check = module["validate_storage"]
        for key in ("DATA_DIR", "BACKUP_DIR", "PERIPHERY_ROOT_DIRECTORY"):
            for path in (
                "/srv/cloud/gdrive/komodo",
                "/srv/cloud-history",
                "/srv/backups",
                "/srv/dumps/miniflux",
                "/srv/torrents/downloads/komodo",
                "/other/exports/komodo",
                "/other",
            ):
                with (
                    self.subTest(key=key, path=path),
                    self.assertRaisesRegex(SystemExit, "komodo"),
                ):
                    check(settings | {"komodo": settings["komodo"] | {key: path}})
        for path in ("/config/keys", "/var/run/docker.sock", "/run/docker.sock"):
            agent = settings["komodo"] | {"PERIPHERY_ROOT_DIRECTORY": path}
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(SystemExit, "PERIPHERY"),
            ):
                check(settings | {"komodo": agent})
        check(
            settings | {"komodo": settings["komodo"] | {"DATA_DIR": "/other/exports2"}}
        )
        settings.pop("komodo")
        check(settings)

    def test_komodo_bootstrap_checks_resolved_secrets_without_disclosing_them(self):
        example = EXAMPLE.read_text()
        errors = {
            "admin": "Invalid Komodo administrator password",
            "jwt": "Invalid Komodo JWT secret",
            "database": "Missing Komodo database password",
        }
        for field, value, valid in (
            ("admin", "abcdefg", False),
            ("admin", "ü" * 7, False),
            ("admin", "ü" * 8, True),
            ("admin", "ü" * 36, True),
            ("admin", "ü" * 37, False),
            ("admin", "x" * 73, False),
            ("jwt", "a" * 31, False),
            ("jwt", "a" * 32, True),
            ("jwt", " " * 32, False),
            ("database", "   ", False),
        ):
            with self.subTest(field=field, length=len(value.encode())):
                self.env["TEST_VALUE"] = value
                self.reader(
                    "passp",
                    f'case "$2" in */komodo/{field}) printf "%s\\n" "$TEST_VALUE" ;; '
                    "*) echo https://example.invalid/synthetic-token ;; esac",
                )
                result = self.cli(ok=valid)
                if not valid:
                    self.assertIn(errors[field], result.stderr)
                if value.strip():
                    self.assertNotIn(value, result.stdout + result.stderr)
        self.reader("passp", "echo https://example.invalid/synthetic-token")
        for username in ("invalid name", "System", "1" * 24, "a" * 101):
            with self.subTest(username=username):
                self.config.write_text(
                    example.replace(
                        'ADMIN_USERNAME = "admin"', f'ADMIN_USERNAME = "{username}"'
                    )
                )
                self.assertIn(
                    "Invalid Komodo administrator name", self.cli(ok=False).stderr
                )

    def test_komodo_render_errors_do_not_forward_chezmoi_output(self):
        render = runpy.run_path(str(SCRIPT))["render"]
        for detail, expected in (
            (b"Invalid Komodo JWT secret", "Invalid Komodo JWT secret"),
            (b"Invalid Komodo JWT secret: synthetic-token", "Rendering failed."),
            (b"synthetic-token", "Rendering failed."),
        ):
            with self.subTest(detail=detail), patch("subprocess.run") as run:
                run.return_value = subprocess.CompletedProcess(
                    [],
                    1,
                    stderr=b"synthetic-token: error calling fail: " + detail + b"\n",
                )
                with self.assertRaises(SystemExit) as error:
                    render({"komodo": {}}, self.home, self.home)
                self.assertTrue(str(error.exception).startswith(expected))
                self.assertNotIn("synthetic-token", str(error.exception))

    def test_komodo_profile_cannot_redirect_compose(self):
        example = EXAMPLE.read_text()
        header = "[data.hosts.nas.komodo]"
        for key in (
            "COMPOSE_FILE",
            "COMPOSE_PROJECT_NAME",
            "COMPOSE_ENV_FILES",
            "ADMIN_USERNAM",
        ):
            with self.subTest(key=key):
                self.config.write_text(
                    example.replace(
                        header, f'{header}\n{key} = "../notify/compose.yaml"'
                    )
                )
                self.assertIn("Komodo settings", self.cli(ok=False).stderr)

    def compose_config(self, stack, dotenv, *, overlay=None):
        if (
            not shutil.which("docker")
            or subprocess.run(
                ["docker", "compose", "version"], env=self.env, capture_output=True
            ).returncode
        ):
            self.skipTest("Docker Compose is not installed")
        env = self.home / "variables"
        env.write_text(dotenv)
        files = ["-f", ROOT / stack / "compose.yaml"]
        if overlay is not None:
            path = self.home / "stacks.yaml"
            path.write_text(overlay)
            files.extend(["-f", path])
        model = subprocess.check_output(
            [
                "docker",
                "compose",
                *files,
                "--env-file",
                env,
                "config",
                "--format",
                "json",
            ],
            cwd=self.home,
            env=self.env,
        )
        return json.loads(model)

    def test_cloud_sync_notify_url_distinguishes_empty_from_unset(self):
        dotenv = "DATA_DIR=/srv/cloud\nHISTORY_DIR=/srv/history\n"
        for setting, expected in (
            ("", "http://notify:8000/notify/homelab"),
            ("NOTIFY_URL=", ""),
            ("NOTIFY_URL=https://example.invalid/a", "https://example.invalid/a"),
        ):
            with self.subTest(setting=setting):
                cfg = self.compose_config("cloud-sync", dotenv + setting)
                env = cfg["services"]["cloud-sync"]["environment"]
                self.assertEqual(env["NOTIFY_URL"], expected)

    def test_komodo_overlay_only_allows_writes_to_backrest_bin(self):
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](self.config, "nas")
        with patch.dict(os.environ, self.env, clear=True):
            before = module["render"](settings, self.home, self.home)
            output = module["render"](
                settings | {"komodo_stacks": ["notify", "backrest"]},
                self.home,
                self.home,
            )
        overlay = output.pop("komodo/config/stacks.yaml")
        self.assertEqual(output, before)
        self.assertEqual(overlay["perm"], 0o600)
        cfg = self.compose_config(
            "komodo", output["komodo/.env"]["contents"], overlay=overlay["contents"]
        )
        services = cfg["services"]
        mounts = {v["target"]: v for v in services["periphery"]["volumes"]}
        root = settings["deploy_path"]
        for service in ("core", "mongo"):
            self.assertNotIn(root, json.dumps(services[service]["volumes"]))
        for path in (
            "/config/keys",
            "/var/run/docker.sock",
            settings["komodo"]["PERIPHERY_ROOT_DIRECTORY"],
        ):
            self.assertIn(path, mounts)
        self.assertEqual(len(mounts), 6)
        for name in ("notify", "backrest", "backrest/bin"):
            path = f"{root}/{name}"
            mount = mounts[path]
            self.assertEqual(mount["type"], "bind")
            self.assertEqual(mount["source"], path)
            self.assertIs(mount["bind"]["create_host_path"], False)
            self.assertEqual(mount.get("read_only", False), name != "backrest/bin")

    def test_komodo_secrets_and_access_are_scoped_to_the_right_services(self):
        self.reader("passp", """printf '%s %s\n' "$2" 'quoted # "$OTHER"'""")
        values = tomllib.loads(EXAMPLE.read_text())["data"]["hosts"]["nas"]["komodo"]
        values["TZ"] = "Europe/Istanbul"
        values["BACKUP_DIR"] = "/srv/custom/komodo"
        with patch.dict(os.environ, self.env, clear=True):
            output = runpy.run_path(str(SCRIPT))["render"](
                {"komodo": values}, self.home, self.home
            )
        self.assertEqual(list(output), ["komodo/.env"])
        cfg = self.compose_config("komodo", output["komodo/.env"]["contents"])
        services = cfg["services"]
        core, mongo, agent = (services[s] for s in ("core", "mongo", "periphery"))
        self.assertTrue(core["init"] and agent["init"])
        self.assertEqual(core["environment"]["TZ"], values["TZ"])
        self.assertEqual(core["environment"]["KOMODO_TIMEZONE"], values["TZ"])
        self.assertEqual(core["ports"][0]["host_ip"], "127.0.0.1")
        self.assertFalse(mongo.get("ports") or agent.get("ports"))
        self.assertTrue(cfg["networks"]["database"]["internal"])
        self.assertTrue(set(mongo["networks"]).isdisjoint(agent["networks"]))
        # Core caches the allowed keys on first startup. Waiting for the
        # agent to be healthy here would make each wait for the other.
        self.assertEqual(
            core["depends_on"]["periphery"]["condition"], "service_started"
        )
        self.assertNotIn("core", agent.get("depends_on", {}))
        self.assertEqual(
            core["environment"]["KOMODO_FIRST_SERVER_NAME"],
            agent["environment"]["PERIPHERY_CONNECT_AS"],
        )
        public_key = core["environment"]["KOMODO_PERIPHERY_PUBLIC_KEYS"]
        self.assertIn(public_key.removeprefix("file:"), core["command"][-1])
        for service, key, entry in [
            (mongo, "MONGO_INITDB_ROOT_PASSWORD", "database"),
            (core, "KOMODO_DATABASE_PASSWORD", "database"),
            (core, "KOMODO_INIT_ADMIN_PASSWORD", "admin"),
            (core, "KOMODO_JWT_SECRET", "jwt"),
        ]:
            self.assertEqual(
                service["environment"][key],
                f'homelab/nas/komodo/{entry} quoted # "$$OTHER"',
            )
        self.assertNotIn("homelab/nas/komodo/", json.dumps(agent))
        self.assertNotIn("core-keys", json.dumps(agent))
        self.assertNotIn("docker.sock", json.dumps([core, mongo]))
        socket = next(
            v for v in agent["volumes"] if v["target"] == "/var/run/docker.sock"
        )
        self.assertEqual(socket["source"], socket["target"])
        for service in services.values():
            for mount in service["volumes"]:
                self.assertEqual(mount["type"], "bind")
                self.assertIs(mount["bind"]["create_host_path"], False)
        keys = next(v for v in core["volumes"] if v["target"] == "/agent-keys")
        self.assertTrue(keys["read_only"])
        self.assertIn(keys["source"], [v["source"] for v in agent["volumes"]])
        backups = next(v for v in core["volumes"] if v["target"] == "/backups")
        self.assertEqual(backups["source"], values["BACKUP_DIR"])
        self.assertFalse(backups.get("read_only", False))
        self.assertNotIn(values["BACKUP_DIR"], json.dumps([mongo, agent]))

    def render_yaml(self, template, settings):
        # Parse the rendered YAML with chezmoi itself, including on CI.
        output = subprocess.check_output(
            [
                "chezmoi",
                "--config",
                "/dev/null",
                "--config-format",
                "toml",
                "--source",
                str(ROOT / "chezmoi"),
                "execute-template",
                "--override-data",
                json.dumps({"homelab": settings}),
                '{{ includeTemplate "' + template + '" . | fromYaml | toJson }}',
            ],
            env=self.env,
            cwd=self.home,
            text=True,
        )
        return json.loads(output)

    def test_notify_url_round_trips_as_one_yaml_key(self):
        url = "https://example.invalid/hook?text=hello: world #1&quiet=yes"
        channel = {"name": "chat", "url": url, "tags": ["primary"]}
        parsed = self.render_yaml(
            "notify/config/private_homelab.yml.tmpl", {"notify_channels": [channel]}
        )
        self.assertEqual(parsed["urls"], [{url: [{"tag": "primary"}]}])

    def test_notify_worker_count_default_and_profile_override(self):
        module = runpy.run_path(str(SCRIPT))
        profile = module["profile"](EXAMPLE, "nas")
        for count in (None, 1, 3):
            with self.subTest(count=count):
                settings = {
                    "deploy_path": profile["deploy_path"],
                    "notify": {"PORT": 8000},
                    "notify_channels": profile["notify_channels"],
                }
                if count is not None:
                    settings["notify"]["APPRISE_WORKER_COUNT"] = count
                module["validate"](settings)
                with patch.dict(os.environ, self.env, clear=True):
                    output = module["render"](settings, self.home, self.home)
                cfg = self.compose_config("notify", output["notify/.env"]["contents"])
                env = cfg["services"]["notify"]["environment"]
                self.assertEqual(env["APPRISE_WORKER_COUNT"], str(count or 2))
                self.assertEqual((env["PUID"], env["PGID"]), ("1000", "1000"))

    def test_notify_rejects_bad_worker_count_before_render(self):
        validate = runpy.run_path(str(SCRIPT))["validate"]
        for value in (0, -1, 1.5, True, "", "auto"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(SystemExit, "APPRISE_WORKER_COUNT"),
            ):
                validate({"notify": {"APPRISE_WORKER_COUNT": value}})

    def test_gatus_strings_round_trip_through_yaml(self):
        condition = r'[BODY] == pat(*"ready"\d*)'
        endpoint = {
            "name": "worker: main",
            "group": "apps",
            "url": "https://example.invalid/",
            "conditions": [condition],
            "headers": {"X-Check": 'a "quoted" value'},
        }
        monitor = {
            "description": 'Check "worker"',
            "endpoints": [endpoint],
            "external": [],
        }
        parsed = self.render_yaml(
            "gatus/config/private_config.yaml.tmpl", {"gatus_monitor": monitor}
        )
        for key, value in endpoint.items():
            self.assertEqual(parsed["endpoints"][0][key], value)
        alert = parsed["alerting"]["custom"]["default-alert"]
        self.assertEqual(alert["description"], monitor["description"])

    def test_daily_report_checks_keep_push_results_separate(self):
        settings = tomllib.loads(EXAMPLE.read_text())["data"]["hosts"]["nas"]
        monitor = runpy.run_path(str(SCRIPT))["gatus_monitor"](settings)
        config = self.render_yaml(
            "gatus/config/private_config.yaml.tmpl", {"gatus_monitor": monitor}
        )
        reports = {
            e["name"]: e for e in config["endpoints"] if e["name"].endswith("-report")
        }
        self.assertEqual(set(reports), {"nas-appdata-report", "nas-cloud-report"})
        self.assertEqual(len(config["external-endpoints"]), 4)
        for job in config["external-endpoints"]:
            alert = {"type": "custom", "failure-threshold": 1, "success-threshold": 1}
            self.assertEqual(job["alerts"], [alert])
            if job["group"] == "cloud-sync":
                self.assertEqual(job["heartbeat"], {"interval": "8h"})
                continue
            self.assertNotIn("heartbeat", job)
            check = reports[job["name"] + "-report"]
            self.assertEqual(check["group"], job["group"])
            self.assertEqual(
                check["url"],
                f"http://127.0.0.1:8080/api/v1/endpoints/backrest_{job['name']}"
                "/response-times/24h/history",
            )
            self.assertNotIn("headers", check)
            self.assertEqual(check["interval"], "15m")
            self.assertEqual(
                check["conditions"], ["[STATUS] == 200", "len([BODY].timestamps) > 0"]
            )
            self.assertEqual(check["alerts"], [alert | {"failure-threshold": 9}])

    def test_daily_report_keys_are_normalized_and_checked_for_collisions(self):
        monitor = runpy.run_path(str(SCRIPT))["gatus_monitor"]
        job = {"group": "Cloud Sync", "name": "NAS_1?%", "heartbeat": "daily"}
        check = {"group": "apps", "name": "test", "url": "https://example.org"}
        options = {"endpoints": [check], "external": [job]}
        settings = {"gatus": {}, "gatus_monitor": options}
        report = monitor(settings)["endpoints"][-1]
        self.assertIn("/cloud-sync_nas-1%3F%25/", report["url"])
        duplicate = check | {"group": "cloud-sync", "name": "nas-1?%_report"}
        for field in ("endpoints", "external"):
            collision = options | {field: [*options[field], duplicate]}
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(SystemExit, "Duplicate"),
            ):
                monitor(settings | {"gatus_monitor": collision})

    def test_gatus_key_uses_go_simple_lowercase_for_non_ascii_names(self):
        module = runpy.run_path(str(SCRIPT))
        for name, key in (
            ("Dot_ФОТО.1", "dot-фото-1"),
            ("İSTANBUL", "istanbul"),
            ("ΔΟΣ", "δοσ"),
        ):
            with self.subTest(name=name):
                job = {"group": "Cloud_Sync", "name": name}
                self.assertEqual(module["gatus_key"](job), "cloud-sync_" + key)
                with self.assertRaisesRegex(SystemExit, "Duplicate"):
                    module["gatus_keys"]([job, job | {"name": key}])

    def test_backrest_hooks_and_daily_checks_use_the_same_gatus_keys(self):
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](EXAMPLE, "nas")
        seed = settings["backrest_seed"]
        seed["host"] = "NAS_1"
        seed["plans"][1]["id"] = "My.Cloud_2"
        jobs = settings["gatus_monitor"]["external"]
        jobs[2]["name"] = "NAS_1-appdata"
        jobs[3]["name"] = "NAS_1-My.Cloud_2"
        module["validate"](settings)
        with patch.dict(os.environ, self.env, clear=True):
            files = module["render"](settings, self.home, self.home)
        yaml = files["gatus/config/config.yaml"]["contents"]
        config = json.loads(files["backrest/config/config.json"]["contents"])
        self.assertEqual(config["plans"][1]["id"], "My.Cloud_2")
        for plan, key in zip(config["plans"], ("nas-1-appdata", "nas-1-my-cloud-2")):
            path = f"/api/v1/endpoints/backrest_{key}/"
            self.assertIn(path + "response-times/24h/history", yaml)
            success, failure = plan["hooks"][-2:]
            for hook, flag in ((success, "true"), (failure, "false")):
                self.assertIn(
                    path + "external?success=" + flag, hook["actionCommand"]["command"]
                )

    def test_duplicate_gatus_sender_keys_are_rejected_without_local_gatus(self):
        module = runpy.run_path(str(SCRIPT))
        settings = module["profile"](EXAMPLE, "nas")
        del settings["gatus"]
        cloud = settings["cloud_sync"] | {"REMOTES": "gdrive Dot_Photos dot.photos"}
        seed = settings["backrest_seed"]
        plans = seed["plans"] + [
            seed["plans"][1] | {"id": name} for name in ("Daily_DB", "daily-db")
        ]
        for changes in (
            {"cloud_sync": cloud},
            {"backrest_seed": seed | {"plans": plans}},
        ):
            with (
                self.subTest(stack=next(iter(changes))),
                self.assertRaisesRegex(SystemExit, "Duplicate Gatus"),
                patch.dict(os.environ, self.env, clear=True),
            ):
                module["render"](settings | changes, self.home, self.home)

    def test_empty_notification_and_repository_settings_are_rejected(self):
        example = EXAMPLE.read_text()
        for field, variables in {
            "notify_channels": ("url",),
            "backrest_seed": ("repo_password", "gatus_token"),
            "gatus_monitor": ("token",),
        }.items():
            section = f"[data.hosts.nas.{field}]"
            prefix, header, rest = example.partition(section)
            self.assertTrue(header)
            for variable in variables:
                with self.subTest(field=field, variable=variable):
                    line = next(
                        s for s in rest.splitlines() if s.startswith(variable + " =")
                    )
                    self.config.write_text(
                        prefix + header + rest.replace(line, f'{variable} = "  "', 1)
                    )
                    self.cli(ok=False)

    def test_incomplete_rtorrent_profile_cannot_replace_the_render(self):
        render = self.home / ".config/homelab/hosts/nas/rtorrent/.env"
        render.parent.mkdir(parents=True)
        render.write_text("unchanged")
        for values in ("", 'WEB_BIND=""\nTZ="Etc/UTC"'):
            with self.subTest(values=values):
                self.config.write_text(TARGET + "[data.hosts.nas.rtorrent]\n" + values)
                self.cli(ok=False)
                self.assertEqual(render.read_text(), "unchanged")

    def test_malformed_secret_references_cannot_become_literal_passwords(self):
        original = self.config.read_text()
        for broken in ("{{passp:}}", "{{passp:incomplete}"):
            with self.subTest(broken=broken):
                self.config.write_text(
                    original.replace("{{passp:homelab/nas/miniflux/db}}", broken)
                )
                self.cli(ok=False)

    def test_retired_stack_is_reported_instead_of_deleted(self):
        self.config.write_text(
            TARGET
            + """
[data.hosts.nas.notify]
PORT=8000
[[data.hosts.nas.notify_channels]]
name="test"
url="https://example.invalid"
tags=["primary"]
"""
        )
        render = self.home / ".config/homelab/hosts/nas/rtorrent/.env"
        render.parent.mkdir(parents=True)
        render.write_text("WEB_BIND=")
        self.assertIn("unmanaged  rtorrent/.env", self.cli("diff").stdout)
        self.cli("verify", ok=False)
        self.assertEqual(render.read_text(), "WEB_BIND=")

    def test_names_and_target_paths(self):
        for name in ("", ".", "../nas", "nas/home", "NAS", "absent"):
            with self.subTest(name=name):
                self.cli("target", host=name, ok=False)
        for directory in ("/", "/var/../etc", "/tmp/*", "/tmp/$HOME", "/tmp/\tdata"):
            with self.subTest(directory=directory):
                self.config.write_text(
                    TARGET.replace('"/srv/example"', json.dumps(directory))
                )
                self.cli("target", ok=False)

    def test_no_profile_symlink(self):
        root = self.home / ".config/homelab/hosts"
        root.mkdir(parents=True)
        (root / "nas").symlink_to(self.home)
        self.cli("diff", ok=False)

    def test_partial_profile_does_not_read_another_host(self):
        self.config.write_text(
            TARGET
            + """
[data.defaults.notify]
PORT = 8888
[[data.defaults.notify_channels]]
url = "{{passp:unused}}"
[data.hosts.nas.notify]
PORT = 8000
[[data.hosts.nas.notify_channels]]
name = "nas"
tags = ["primary"]
url = "https://example.invalid"
[data.hosts.other]
deploy_host = "another"
deploy_path = "/srv/other"
[data.hosts.other.rtorrent]
TZ = "UTC"
"""
        )
        self.reader("passp", "exit 1")
        self.assertEqual(
            self.cli("status").stdout.splitlines(),
            ["notify/.env", "notify/config/homelab.yml"],
        )
        self.cli(host="other", ok=False)
