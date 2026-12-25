"""Test resource registration without Docker, passwords or a running Komodo."""

import copy
import hashlib
import importlib.util
import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("komodo", ROOT / "scripts/komodo.py")
komodo = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    spec.loader.exec_module(komodo)

GATUS_REPO = {"gatus": "example/homelab"}


class FakeCore:
    server = "local"

    def __init__(self):
        self.stacks = []
        self.procedures = []
        self.created = []
        self.updated = []

    def call(self, operation, **params):
        if operation == "ListServers":
            return [{"name": "local", "id": "server", "info": {"state": "Ok"}}]
        if operation == "ListContainers":
            return [{"id": "id"}]
        if operation == "ListFullStacks":
            return self.stacks
        if operation == "ListFullProcedures":
            return self.procedures
        if operation == "CreateStack":
            name = params["name"]
            self.created.append((operation, name))
            config = params["config"]
            config.update(pre_deploy={"command": ""}, post_deploy={"command": ""})
            self.stacks.append(
                dict(
                    **params,
                    template=False,
                    _id={"$oid": "id-" + name},
                    info={
                        "remote_contents": [{"path": f} for f in config["file_paths"]]
                    },
                )
            )
            return self.stacks[-1]
        if operation == "UpdateStack":
            self.updated.append(copy.deepcopy(params))
            (stack,) = [s for s in self.stacks if s["_id"]["$oid"] == params["id"]]
            stack["config"].update(params["config"])
            return stack
        if operation == "CreateProcedure":
            self.created.append((operation, params["name"]))
            execution = params["config"]["stages"][0]["executions"][0]["execution"]
            assert execution["type"] == "DeployStack"
            execution["params"]["stack"] = "id-" + execution["params"]["stack"]
            self.procedures.append(dict(**params, template=False))
            return self.procedures[-1]
        if operation == "ListStackServices":
            return [{"state": "Running", "service": "test"}]
        raise AssertionError(operation)


class KomodoTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeCore()
        self.names = ("notify", "beszel", "backrest")
        self.before = {name: {"test": ("id", "time")} for name in self.names}
        self.before["komodo"] = {
            "core": ("coreid", "time"),
            "periphery": ("agentid", "time"),
        }
        self.remote = type("Remote", (), {"root": "/srv/lab"})()
        self.enterContext(patch.object(komodo, "Core", return_value=self.api))
        self.inventory = self.enterContext(
            patch.object(komodo, "inventory", return_value=self.before)
        )
        self.enterContext(patch.object(komodo, "check_files", return_value=([], "ok")))
        self.enterContext(patch.object(komodo, "check_management"))
        self.projects = self.enterContext(patch.object(komodo, "check_projects"))
        self.preview = self.enterContext(patch.object(komodo, "preview_image"))
        self.enterContext(patch("builtins.print"))

    def adopt(self, apply=True, **options):
        komodo.adopt(
            self.remote, self.names, {"komodo/.env": {"contents": ""}}, apply, **options
        )

    def existing_gatus(self):
        self.names = ("gatus", *self.names)
        self.before["gatus"] = {"test": ("id", "time")}
        self.adopt()
        self.api.created.clear()
        return self.api.stacks[0]

    def configure_gatus(self, repo=GATUS_REPO):
        self.adopt(False, image_sources=repo, configure_images=True)

    def test_enabling_status_alerts_keeps_the_quiesce_guard(self):
        with patch.dict(komodo.QUIESCE_GUARD, {"beszel": "alert"}):
            for sources in (None, {"beszel": "example/homelab"}):
                config = komodo.stack_config(
                    "server", "/srv/lab", "beszel", self.names, sources
                )
                self.assertTrue(config["send_alerts"])
                self.assertTrue(config["send_unhealthy_alerts"])
                self.assertIn("up", config["compose_cmd_wrapper_include"])
                self.assertIn(
                    "--quiesce" if sources else "komodo-up.sh",
                    config["compose_cmd_wrapper"],
                )

    def test_beszel_keeps_the_quiesce_guard_during_image_selection(self):
        self.adopt()
        original = copy.deepcopy(self.api.stacks)
        procedures = copy.deepcopy(self.api.procedures)
        inputs = {"beszel": "example/homelab"}
        self.adopt(False, image_sources=inputs, configure_images=True)
        self.preview.assert_called_once_with(
            self.remote, "agentid", "beszel", "example/homelab", guarded=True
        )
        change = {
            "compose_cmd_wrapper": "bash scripts/komodo-image.sh example/homelab --quiesce [[COMPOSE_COMMAND]]",
            "compose_cmd_wrapper_include": ["config", "pull", "up"],
        }
        original[1]["config"].update(change)
        self.assertEqual(self.api.stacks, original)
        self.assertFalse(self.api.stacks[1]["config"]["send_alerts"])
        self.assertEqual(self.api.procedures, procedures)
        self.assertEqual(self.api.updated, [{"id": "id-beszel", "config": change}])
        standalone = komodo.stack_config(
            "server", "/srv/lab", "beszel", ("beszel",), inputs
        )
        self.assertNotIn("--quiesce", standalone["compose_cmd_wrapper"])
        self.assertTrue(standalone["send_alerts"])

    def test_miniflux_and_rtorrent_keep_quiesce_when_enabling_image_selection(self):
        projects = ("miniflux", "rtorrent")
        self.names = (*projects, *self.names)
        for project in projects:
            self.before[project] = {"test": ("id", "time")}
        self.adopt()
        procedures = copy.deepcopy(self.api.procedures)
        self.adopt(
            False,
            image_sources=dict.fromkeys(projects, "example/homelab"),
            configure_images=True,
        )
        self.assertEqual(self.preview.call_count, len(projects))
        for i, project in enumerate(projects):
            self.preview.assert_any_call(
                self.remote, "agentid", project, "example/homelab", guarded=True
            )
            self.assertFalse(self.api.stacks[i]["config"]["send_alerts"])
        self.assertEqual(
            self.api.updated,
            [
                {
                    "id": f"id-{project}",
                    "config": {
                        "compose_cmd_wrapper": "bash scripts/komodo-image.sh example/homelab --quiesce [[COMPOSE_COMMAND]]",
                        "compose_cmd_wrapper_include": ["config", "pull", "up"],
                    },
                }
                for project in projects
            ],
        )
        self.assertEqual(self.api.procedures, procedures)

    def test_enable_notify_and_cloud_sync_without_rewriting_existing_gatus(self):
        self.names = ("cloud-sync", *self.names)
        self.before["cloud-sync"] = {"test": ("id", "time")}
        self.existing_gatus()
        self.configure_gatus()
        self.api.updated.clear()
        original = copy.deepcopy(self.api.stacks)
        procedures = copy.deepcopy(self.api.procedures)
        sources = dict.fromkeys(("gatus", "notify", "cloud-sync"), "example/homelab")
        # A late failure must not partially enable image selection.
        with patch.object(
            komodo, "preview_image", side_effect=[None, None, SystemExit]
        ):
            with self.assertRaises(SystemExit):
                self.adopt(False, image_sources=sources, configure_images=True)
        self.assertEqual(self.api.stacks, original)
        self.assertEqual(self.api.updated, [])

        for _ in range(2):
            self.adopt(False, image_sources=sources, configure_images=True)
        self.assertCountEqual(
            [change["id"] for change in self.api.updated],
            ["id-notify", "id-cloud-sync"],
        )
        for stack in original:
            if stack["name"] in ("notify", "cloud-sync"):
                stack["config"].update(
                    compose_cmd_wrapper="bash scripts/komodo-image.sh example/homelab [[COMPOSE_COMMAND]]",
                    compose_cmd_wrapper_include=["config", "pull", "up"],
                )
        self.assertEqual(self.api.stacks, original)
        self.assertEqual(self.api.procedures, procedures)
        self.assertEqual(self.api.created, [])

    def test_only_explicit_gatus_update_changes_the_existing_wrapper_once(self):
        stack = self.existing_gatus()
        stack["config"]["description"] = "operator setting"
        stacks = copy.deepcopy(self.api.stacks)
        procedures = copy.deepcopy(self.api.procedures)
        self.adopt(False, image_sources=GATUS_REPO)
        self.preview.assert_called_once_with(
            self.remote, "agentid", "gatus", "example/homelab", guarded=False
        )
        with self.assertRaisesRegex(SystemExit, "komodo.images"):
            self.adopt(image_sources=GATUS_REPO)
        self.assertEqual(self.api.updated, [])
        self.assertEqual(self.api.stacks, stacks)

        self.configure_gatus()
        self.configure_gatus()
        self.adopt(image_sources=GATUS_REPO)
        change = {
            "compose_cmd_wrapper": "bash scripts/komodo-image.sh example/homelab [[COMPOSE_COMMAND]]",
            "compose_cmd_wrapper_include": ["config", "pull", "up"],
        }
        stacks[0]["config"].update(change)
        self.assertEqual(
            self.api.updated, [{"id": stack["_id"]["$oid"], "config": change}]
        )
        self.assertEqual(self.api.created, [])
        self.assertEqual(self.api.stacks, stacks)
        self.assertEqual(self.api.procedures, procedures)
        self.assertEqual(self.projects.call_args.args[-1], GATUS_REPO)
        self.inventory.assert_called_with(self.remote, self.names, GATUS_REPO)

    def test_gatus_update_requires_opt_in_and_registered_resources(self):
        with self.assertRaises(SystemExit):
            self.configure_gatus()
        self.names = ("gatus", *self.names)
        self.before["gatus"] = {"test": ("id", "time")}
        with self.assertRaises(SystemExit):
            self.configure_gatus()
        self.assertEqual(self.api.created, [])
        self.assertEqual(self.api.updated, [])
        self.adopt()
        self.api.created.clear()
        with self.assertRaises(SystemExit):
            self.configure_gatus(None)
        self.api.procedures.pop()
        with self.assertRaises(SystemExit):
            self.configure_gatus()
        self.assertEqual(self.api.created, [])
        self.assertEqual(self.api.updated, [])

    def test_import_then_images_can_share_one_profile(self):
        self.names = ("notify",)
        self.adopt()
        self.api.created.clear()
        notify = copy.deepcopy(self.api.stacks[0])

        self.names = ("notify", "gatus")
        self.before["gatus"] = {"test": ("id", "time")}
        sources = dict.fromkeys(self.names, "example/homelab")
        self.adopt(False, image_sources=sources)
        with self.assertRaisesRegex(SystemExit, "komodo.import"):
            self.adopt(False, image_sources=sources, configure_images=True)
        self.assertEqual(self.api.created, [])
        self.assertEqual(self.api.updated, [])

        self.preview.reset_mock()
        with patch("builtins.print") as output:
            self.adopt(image_sources=sources)
        self.preview.assert_called_once_with(
            self.remote, "agentid", "gatus", "example/homelab", guarded=False
        )
        self.assertIn("komodo.images", output.call_args.args[0])
        self.assertEqual(
            self.api.created,
            [("CreateStack", "gatus"), ("CreateProcedure", "update-gatus")],
        )
        self.assertEqual(self.api.stacks[0], notify)
        self.assertEqual(self.api.updated, [])
        self.adopt(False, image_sources=sources)
        self.adopt(False, image_sources=sources, configure_images=True)
        self.adopt(image_sources=sources)
        self.assertEqual([update["id"] for update in self.api.updated], ["id-notify"])
        self.assertEqual(len(self.api.created), 2)

    def test_mixed_import_rechecks_pending_wrapper_edits(self):
        self.names = ("notify",)
        self.adopt()
        self.api.procedures.clear()
        self.api.created.clear()
        sources = {"notify": "example/homelab"}
        # A concurrent change to an existing wrapper must not pass the
        # post-import check simply because no resources are missing.
        original = self.api.call

        def change_during_import(operation, **params):
            if operation == "CreateProcedure":
                self.api.stacks[0]["config"].update(
                    komodo.stack_config(
                        "server", self.remote.root, "notify", self.names, sources
                    )
                )
            return original(operation, **params)

        with patch.object(self.api, "call", side_effect=change_during_import):
            with self.assertRaisesRegex(SystemExit, "Incomplete import"):
                self.adopt(image_sources=sources)
        self.assertEqual(self.api.updated, [])

    def test_import_previews_only_new_image_stacks_before_any_writes(self):
        self.names = ("notify",)
        self.adopt(image_sources={"notify": "example/homelab"})
        self.api.created.clear()
        self.preview.reset_mock()

        self.names = ("notify", "backrest", "beszel")
        sources = dict.fromkeys(("notify", "beszel"), "example/homelab")
        self.preview.side_effect = SystemExit("Invalid image")
        with self.assertRaisesRegex(SystemExit, "Invalid image"):
            self.adopt(image_sources=sources)
        self.preview.assert_called_once_with(
            self.remote, "agentid", "beszel", "example/homelab", guarded=True
        )
        self.assertEqual(self.api.created, [])

        self.preview.side_effect = None
        self.adopt(image_sources=sources)
        self.preview.reset_mock()
        self.adopt(image_sources=sources)
        self.preview.assert_not_called()

    def test_gatus_update_refuses_custom_settings_and_late_conflicts(self):
        stack = self.existing_gatus()
        for target, key, value in (
            (stack["config"], "compose_cmd_wrapper", "custom [[COMPOSE_COMMAND]]"),
            (stack["config"], "compose_cmd_wrapper_include", ["config", "pull"]),
            (stack["config"], "pre_deploy", {"command": "custom"}),
            (stack["info"], "deployed_project_name", "other"),
            (self.api.procedures[-1]["config"], "schedule_enabled", True),
        ):
            with (
                self.subTest(key=key),
                patch.dict(target, {key: value}),
                self.assertRaises(SystemExit),
            ):
                self.configure_gatus()
        self.assertEqual(self.api.created, [])
        self.assertEqual(self.api.updated, [])

    def test_preview_then_import_then_retry(self):
        self.adopt(False)
        self.assertEqual(self.api.created, [])
        self.adopt()
        self.adopt()
        self.assertEqual(len(self.api.created), 6)
        for stack, procedure, name in zip(
            self.api.stacks, self.api.procedures, self.names, strict=True
        ):
            c = stack["config"]
            self.assertEqual(c["project_name"], name)
            self.assertEqual(c["send_alerts"], name != "beszel")
            self.assertTrue(c["send_unhealthy_alerts"])
            self.assertEqual(c["ignore_services"], [])
            self.assertEqual(c["run_directory"], f"/srv/lab/{name}")
            self.assertEqual(
                c["file_paths"],
                ["compose.yaml"]
                + ([] if name == "notify" else ["compose.override.yaml"]),
            )
            self.assertEqual(
                (c["environment"], c["config_files"], c["additional_env_files"]),
                ("", [], []),
            )
            self.assertFalse(
                c["auto_update"] or c["webhook_enabled"] or c["destroy_before_deploy"]
            )
            if name in ("backrest", "beszel"):
                prefix = "../backrest/" if name == "beszel" else ""
                self.assertEqual(
                    c["compose_cmd_wrapper"],
                    f"bash {prefix}scripts/komodo-up.sh [[COMPOSE_COMMAND]]",
                )
                self.assertEqual(c["compose_cmd_wrapper_include"], ["config", "up"])
            else:
                self.assertEqual(c["compose_cmd_wrapper_include"], ["config"])
                self.assertIn(
                    "--no-interpolate --no-env-resolution", c["compose_cmd_wrapper"]
                )
            proc = procedure["config"]
            self.assertTrue(proc["failure_alert"])
            self.assertFalse(proc["schedule_enabled"] or proc["webhook_enabled"])
            params = proc["stages"][0]["executions"][0]["execution"]["params"]
            self.assertEqual(params["stack"], "id-" + name)
            self.assertTrue(params["auto_pull"])
            self.assertEqual(params["services"], [])

    def test_late_conflict_does_not_create_earlier_resources(self):
        self.api.procedures.append({"name": "update-backrest"})
        with self.assertRaises(SystemExit):
            self.adopt()
        self.assertEqual(self.api.created, [])

    def test_modified_resources_are_never_overwritten(self):
        self.adopt()
        for target, key, value in (
            (self.api.stacks[2]["config"], "compose_cmd_wrapper", ""),
            (self.api.stacks[2]["config"], "ignore_services", ["quiesce"]),
            (self.api.stacks[1]["info"], "deployed_project_name", "other"),
            (self.api.procedures[0]["config"], "schedule_enabled", True),
        ):
            with (
                self.subTest(key=key),
                patch.dict(target, {key: value}),
                self.assertRaises(SystemExit),
            ):
                self.adopt()
        self.assertEqual(len(self.api.created), 6)

    def test_restart_is_detected(self):
        changed = copy.deepcopy(self.before)
        changed["notify"]["test"] = ("id", "later")
        self.inventory.side_effect = [self.before, self.before, changed]
        with self.assertRaisesRegex(SystemExit, "start time"):
            self.adopt()

    def test_change_during_preflight_prevents_all_writes(self):
        with patch.object(
            komodo, "check_files", side_effect=[([], "first"), ([], "second")]
        ):
            with self.assertRaisesRegex(SystemExit, "changed during"):
                self.adopt()
        self.assertEqual(self.api.created, [])


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.expected = {
            path: {"contents": "fake"}
            for path in ["komodo/.env", "komodo/config/stacks.yaml", "notify/.env"]
        }
        self.remote = type("Remote", (), {"root": "/srv/lab"})()
        self.names = ("notify",)
        self.paths = (
            "komodo/compose.yaml",
            "komodo/.env",
            "notify/compose.yaml",
            "notify/.env",
            "komodo/config/stacks.yaml",
        )
        self.fixture = {
            k: b"fake" if k in self.expected else (ROOT / k).read_bytes()
            for k in self.paths
        }

    def rows(self):
        return "".join(
            f"{hashlib.sha256(data).hexdigest()}  {path}\n"
            for path, data in self.fixture.items()
        ).encode()

    def test_exact_application_revision(self):
        with patch.object(komodo, "capture", return_value=self.rows()):
            komodo.check_revision(
                *komodo.check_files(self.remote, self.names, self.expected), True
            )

    def test_gatus_wrapper_must_match_even_after_hash_approval(self):
        wrapper = "gatus/scripts/komodo-image.sh"
        self.expected["gatus/.env"] = {"contents": "fake"}
        self.fixture = {
            "komodo/compose.yaml": self.fixture["komodo/compose.yaml"],
            "komodo/.env": b"fake",
            "gatus/compose.yaml": (ROOT / "gatus/compose.yaml").read_bytes(),
            "gatus/.env": b"fake",
            "komodo/config/stacks.yaml": b"fake",
            wrapper: (ROOT / komodo.IMAGE_SCRIPT).read_bytes(),
        }
        with patch.object(komodo, "capture", return_value=self.rows()) as capture:
            different, _ = komodo.check_files(
                self.remote, ("gatus",), self.expected, GATUS_REPO
            )
            self.assertEqual(different, [])
            self.assertIn(wrapper, capture.call_args.args[1])
        self.fixture[wrapper] = b"modified wrapper"
        with (
            patch.object(komodo, "capture", return_value=self.rows()),
            patch.dict(
                os.environ, KOMODO_REVIEWED=hashlib.sha256(self.rows()).hexdigest()
            ),
            self.assertRaisesRegex(SystemExit, "komodo-image.sh"),
        ):
            komodo.check_files(self.remote, ("gatus",), self.expected, GATUS_REPO)

    def test_approval_is_specific_to_the_reviewed_snapshot(self):
        self.fixture["notify/compose.yaml"] = b"previous"
        with (
            patch.object(komodo, "capture", return_value=self.rows()),
            patch("builtins.print") as out,
        ):
            komodo.check_revision(
                *komodo.check_files(self.remote, self.names, self.expected), False
            )
            with self.assertRaises(SystemExit):
                komodo.check_revision(
                    *komodo.check_files(self.remote, self.names, self.expected), True
                )
            approval = hashlib.sha256(self.rows()).hexdigest()
            self.assertIn(approval, str(out.call_args_list))
            with patch.dict(os.environ, KOMODO_REVIEWED=approval):
                komodo.check_revision(
                    *komodo.check_files(self.remote, self.names, self.expected), True
                )
                self.fixture["notify/.env"] = b"changed"
                with (
                    patch.object(komodo, "capture", return_value=self.rows()),
                    self.assertRaises(SystemExit),
                ):
                    komodo.check_revision(
                        *komodo.check_files(self.remote, self.names, self.expected),
                        True,
                    )

    def test_management_settings_cannot_be_approved_by_hash(self):
        self.fixture["komodo/config/stacks.yaml"] = b"modified"
        with (
            patch.object(komodo, "capture", return_value=self.rows()),
            patch.dict(
                os.environ, KOMODO_REVIEWED=hashlib.sha256(self.rows()).hexdigest()
            ),
            self.assertRaises(SystemExit),
        ):
            komodo.check_revision(
                *komodo.check_files(self.remote, self.names, self.expected), True
            )


class TransportTest(unittest.TestCase):
    def test_preview_warns_before_a_github_only_upgrade(self):
        remote = type("Remote", (), {"root": "/srv/lab"})()
        line = (
            "gatus: deployed v5.8.0, GitHub v5.9.0, installed v5.8.0, selected v5.9.0"
        )
        with (
            patch.object(komodo, "capture", return_value=line.encode()) as send,
            patch("sys.stderr", new_callable=io.StringIO) as errors,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            komodo.preview_image(remote, "agent", "gatus", "example/homelab")
            self.assertIn("autostart", errors.getvalue())
            self.assertEqual(output.getvalue(), line + "\n")
            errors.seek(0)
            errors.truncate()
            send.return_value = line.replace("v5.8.0", "v5.9.0").encode()
            komodo.preview_image(remote, "agent", "gatus", "example/homelab")
            self.assertEqual(errors.getvalue(), "")

    def test_rtorrent_preview_accepts_full_tags_and_an_explicit_missing_manifest(self):
        remote = type("Remote", (), {"root": "/srv/lab"})()
        tag = "5.3.25-0.16.28"

        def preview(github, *, ok):
            line = f"rtorrent: deployed {tag}, GitHub {github}, installed {tag}, selected {tag}"
            with (
                patch.object(komodo, "capture", return_value=line.encode()) as send,
                patch("builtins.print") as show,
            ):
                if ok:
                    komodo.preview_image(
                        remote, "agent", "rtorrent", "example/homelab", guarded=True
                    )
                    show.assert_called_once_with(line)
                else:
                    with self.assertRaisesRegex(
                        SystemExit, "Invalid rtorrent selection preview"
                    ):
                        komodo.preview_image(
                            remote, "agent", "rtorrent", "example/homelab", guarded=True
                        )
                    show.assert_not_called()
                self.assertIn(" --quiesce preview", send.call_args.args[1])

        for github in (tag, "5.3.26-0.16.27 (ignored)", "missing (404)", "unavailable"):
            preview(github, ok=True)
        for github in ("5.3.25", "missing (403)", "unavailable\nprivate", tag + "-r1"):
            preview(github, ok=False)

    def test_miniflux_preview_needs_both_database_services_and_the_app(self):
        remote = type("Remote", (), {"root": "/srv/lab"})()
        app = "miniflux: deployed 2.3.6, GitHub 2.3.5, installed 2.3.6, selected 2.3.6"
        db = "db: deployed 19.0-alpine, GitHub 16-alpine (ignored), installed 19.0-alpine, selected 19.0-alpine"
        dump = db.replace("db:", "db-dump:")
        summary = f"{app}\n{db}\n{dump}"
        with (
            patch.object(komodo, "capture", return_value=summary.encode()) as send,
            patch("builtins.print") as show,
        ):
            komodo.preview_image(
                remote, "agent", "miniflux", "example/homelab", guarded=True
            )
            self.assertIn(" --quiesce preview", send.call_args.args[1])
            for bad in (
                f"{app}\n{db}",
                f"{app}\n{dump}\n{db}",
                summary + "\nsecret",
                summary.replace("19.0-alpine", "19-alpine"),
            ):
                send.return_value = bad.encode()
                with self.assertRaisesRegex(
                    SystemExit, "Invalid miniflux selection preview"
                ):
                    komodo.preview_image(
                        remote, "agent", "miniflux", "example/homelab", guarded=True
                    )
            show.assert_called_once_with(summary)

    def test_beszel_preview_needs_both_service_lines_in_order(self):
        remote = type("Remote", (), {"root": "/srv/lab"})()
        hub = "beszel: deployed 0.21.2, GitHub 0.21 (ignored), installed 0.21.2, selected 0.21.2"
        agent = "beszel-agent: deployed 0.21.0, GitHub 0.21 (ignored), installed 0.21.0, selected 0.21.0"
        summary = f"{hub}\n{agent}"
        with (
            patch.object(komodo, "capture", return_value=summary.encode()) as send,
            patch("builtins.print") as show,
        ):
            komodo.preview_image(
                remote, "agent", "beszel", "example/homelab", guarded=True
            )
            self.assertIn(" --quiesce preview", send.call_args.args[1])
            show.assert_called_once_with(summary)
            for bad in (hub, f"{hub}\n{hub}", f"{agent}\n{hub}", summary + "\nsecret"):
                send.return_value = bad.encode()
                with self.assertRaisesRegex(
                    SystemExit, "Invalid beszel selection preview"
                ):
                    komodo.preview_image(
                        remote, "agent", "beszel", "example/homelab", guarded=True
                    )
            show.assert_called_once_with(summary)

    def test_preview_identifies_the_stack_even_with_a_short_github_tag(self):
        remote = type("Remote", (), {"root": "/srv/lab"})()
        for name in ("notify", "cloud-sync"):
            summary = f"{name}: deployed 1.76.1, GitHub 1.76 (ignored), installed 1.76.1, selected 1.76.1"
            with (
                patch.object(komodo, "capture", return_value=summary.encode()) as send,
                patch("builtins.print") as show,
            ):
                komodo.preview_image(remote, "agent", name, "example/homelab")
                show.assert_called_once_with(summary)
                self.assertIn(f"-w /srv/lab/{name} ", send.call_args.args[1])
                with self.assertRaises(SystemExit):
                    komodo.preview_image(remote, "agent", "gatus", "example/homelab")

    def test_preview_runs_only_the_helper_and_prints_only_a_version_summary(self):
        remote = type("Remote", (), {"root": "/srv/lab"})()
        summary = "gatus: deployed v5.8.0, GitHub unavailable, installed v5.7.0, selected v5.8.0"
        with (
            patch.object(komodo, "capture", return_value=summary.encode()) as send,
            patch("builtins.print") as show,
        ):
            komodo.preview_image(remote, "agent", "gatus", "example/homelab")
            send.assert_called_once_with(
                remote,
                "docker exec -w /srv/lab/gatus agent bash scripts/komodo-image.sh example/homelab preview",
            )
            show.assert_called_once_with(summary)
            send.return_value += b"\nprivate data"
            with self.assertRaisesRegex(
                SystemExit, "^Invalid gatus selection preview$"
            ):
                komodo.preview_image(remote, "agent", "gatus", "example/homelab")
            show.assert_called_once_with(summary)

    def test_update_stack_uses_write_api(self):
        with patch.object(
            komodo,
            "capture",
            side_effect=[b'{"type":"Jwt","data":{"jwt":"sample-token"}}', b"{}"],
        ) as send:
            api = komodo.Core(
                None, "abc", 'ADMIN_PASSWORD="sample"\nSERVER_NAME="sample"'
            )
            api.call(
                "UpdateStack", id="id-gatus", config={"compose_cmd_wrapper": "custom"}
            )
        self.assertIn("127.0.0.1:9120/write", send.call_args.args[1])
        self.assertIn(b"UpdateStack", send.call_args.args[2])

    def test_only_opted_in_gatus_can_have_exactly_one_stdin_overlay(self):
        root = "/srv/lab"
        remote = type("Remote", (), {"root": root})()
        names = ("notify", "gatus")
        rows = []
        for project, service in (
            ("komodo", "core"),
            ("komodo", "mongo"),
            ("komodo", "periphery"),
            ("notify", "notify"),
            ("gatus", "gatus"),
        ):
            directory = f"{root}/{project}"
            files = f"{directory}/compose.yaml"
            if service == "periphery":
                files += f",{directory}/config/stacks.yaml"
            rows.append(
                f"{'a' * 64} time running healthy {project} {service} {directory} {files}"
            )
        data = "\n".join(rows)
        for suffix in ("", ",-"):
            with patch.object(komodo, "capture", return_value=(data + suffix).encode()):
                self.assertIn("gatus", komodo.inventory(remote, names, GATUS_REPO))
        for repo, wrong in (
            (None, data + ",-"),
            (GATUS_REPO, data + ",-,-"),
            (GATUS_REPO, data + ",/wrong"),
            (GATUS_REPO, data.replace("notify/compose.yaml", "notify/compose.yaml,-")),
            (
                GATUS_REPO,
                data.replace("gatus/compose.yaml", "other/compose.yaml") + ",-",
            ),
        ):
            with (
                self.subTest(repo=repo, labels=wrong),
                patch.object(komodo, "capture", return_value=wrong.encode()),
                self.assertRaises(SystemExit),
            ):
                komodo.inventory(remote, names, repo)

    def test_private_values_stay_on_stdin(self):
        with patch.object(
            komodo,
            "capture",
            side_effect=[b'{"type":"Jwt","data":{"jwt":"sample-token"}}', b"[]"],
        ) as send:
            api = komodo.Core(
                None, "abc", 'ADMIN_PASSWORD="sample$$value"\nSERVER_NAME="sample"'
            )
            api.call("ListServers")
        login, read = send.call_args_list
        self.assertIn(b"sample$value", login.args[2])
        self.assertNotIn("sample", login.args[1])
        self.assertNotIn("sample", read.args[1])
        self.assertIn(b"Bearer sample-token", read.args[2])
        self.assertIn("127.0.0.1:9120/read", read.args[1])

    def test_identity_checks_docker_labels(self):
        root = "/srv/lab"
        remote = type("Remote", (), {"root": root})()
        rows = []
        for name, service in (
            ("komodo", "core"),
            ("komodo", "mongo"),
            ("komodo", "periphery"),
            ("notify", "notify"),
        ):
            directory = f"{root}/{name}"
            files = directory + "/compose.yaml"
            if service == "periphery":
                files += "," + directory + "/config/stacks.yaml"
            if service == "mongo":
                files += ",-"
            rows.append(
                f"{'a' * 64} time running healthy {name} {service} {directory} {files}"
            )
        data = "\n".join(rows)
        with patch.object(komodo, "capture", return_value=data.encode()):
            self.assertIn("notify", komodo.inventory(remote, ["notify"]))
        for wrong in (
            data.replace(",-", ",/wrong"),
            data.replace(root, "/wrong"),
            data + ",/other.yaml",
            data.replace("healthy", "unhealthy"),
            data + "\n" + rows[-1],
        ):
            with (
                patch.object(komodo, "capture", return_value=wrong.encode()),
                self.assertRaises(SystemExit),
            ):
                komodo.inventory(remote, ["notify"])
