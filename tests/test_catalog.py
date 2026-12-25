"""Cross-check managed projects against the checked-in Compose and Quiesce plans."""

import json
import os
import runpy
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    from komodo_check import IMAGES, QUIESCE_GUARD, compose_files, image_version

    import komodo

    STACKS = runpy.run_path(str(ROOT / "scripts/profile.py"))["STACKS"]


class CatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = json.loads(
            subprocess.check_output(
                [
                    "chezmoi",
                    "--config",
                    "/dev/null",
                    "--config-format",
                    "toml",
                    "--source",
                    ROOT,
                    "execute-template",
                    '{{ include "backrest/quiesce.yaml" | fromYaml | toJson }}',
                ],
                cwd=ROOT,
            )
        )
        plan = config["plans"]["appdata"]
        cls.owner = plan["hook_owner"]["docker"]["compose"]
        cls.targets = {key: config["targets"][key] for key in plan["targets"]}

    def test_guard_and_alert_policy_covers_managed_appdata_projects(self):
        # A host may select any subset of the managed projects. External
        # targets can also participate in Quiesce without a Komodo procedure.
        projects = {t["docker"]["compose"]["project"] for t in self.targets.values()}
        self.assertEqual(projects.intersection(STACKS), QUIESCE_GUARD.keys())
        for name, alerts in QUIESCE_GUARD.items():
            with self.subTest(project=name):
                self.assertIn(alerts, ("mute", "alert"))
                for images in (False, True) if name in IMAGES else (False,):
                    source = {name: "example/homelab"} if images else {}
                    config = komodo.stack_config(
                        "id", "/srv", name, ("backrest", name), source
                    )
                    self.assertIn("up", config["compose_cmd_wrapper_include"])
                    self.assertIn(
                        "--quiesce" if images else "komodo-up.sh",
                        config["compose_cmd_wrapper"],
                    )
                    self.assertEqual(config["send_alerts"], alerts == "alert")
                    self.assertTrue(config["send_unhealthy_alerts"])

    def test_compose_files_match_override_templates(self):
        templates = (ROOT / "chezmoi").glob("*/private_compose.override.yaml.tmpl")
        self.assertCountEqual(
            (p.parent.name for p in templates),
            (name for name in STACKS if "compose.override.yaml" in compose_files(name)),
        )

    def test_compose_images_and_quiesce_targets(self):
        if (
            not shutil.which("docker")
            or subprocess.run(
                ["docker", "compose", "version"], capture_output=True
            ).returncode
        ):
            if os.getenv("CI"):
                self.fail("Docker Compose is required in CI")
            self.skipTest("Docker Compose is not installed")
        services = {}
        self.assertLessEqual(IMAGES.keys(), set(STACKS))
        for name in STACKS:
            model = json.loads(
                subprocess.check_output(
                    [
                        "docker",
                        "compose",
                        "-p",
                        name,
                        "--env-file",
                        ".env.example",
                        "-f",
                        "compose.yaml",
                        "config",
                        "--format",
                        "json",
                        "--no-interpolate",
                        "--no-env-resolution",
                    ],
                    cwd=ROOT / name,
                    env={"PATH": os.environ["PATH"], "HOME": str(Path.home())},
                )
            )["services"]
            services[name] = model
            if name in IMAGES:
                # Compose can reorder services. Match each tag to its service.
                self.assertEqual(model.keys(), IMAGES[name].keys(), name)
                for key, service in model.items():
                    self.assertTrue(image_version(name, key, service["image"]))

        self.assertEqual(self.owner, {"project": "backrest", "service": "backrest"})
        self.assertEqual(services["backrest"]["backrest"]["container_name"], "backrest")
        containers = {}
        for key, target in self.targets.items():
            ref = target["docker"]["compose"]
            if ref["project"] in services:
                service = services[ref["project"]][ref["service"]]
                if container := service.get("container_name"):
                    self.assertNotIn(container, containers)
                    containers[container] = key
        required = {
            "beszel",
            "beszel-agent",
            "rtorrent",
            "miniflux",
            "miniflux-db",
            "miniflux-db-dump",
        }
        self.assertLessEqual(required, containers.keys())
        db = containers["miniflux-db"]
        self.assertEqual(self.targets[db]["ready"], "healthy")
        for client in ("miniflux", "miniflux-db-dump"):
            self.assertIn(db, self.targets[containers[client]]["requires"])
