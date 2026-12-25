"""Exercise the Komodo wrapper with local stand-ins for GitHub and Docker."""

import json
import os
import re
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/komodo-image.sh"
IMAGE = "twinproduction/gatus:"
RTORRENT = "crazymax/rtorrent-rutorrent:"
COMPOSE = "docker compose -p gatus -f compose.yaml --env-file .env"
BESZEL = (
    "docker compose -p beszel -f compose.yaml -f compose.override.yaml --env-file .env"
)
PULL = "pull --ignore-buildable"
UP = "up -d"


def manifest(tag):
    return f"services:\n  gatus:\n    image: {IMAGE}{tag}\n"


def beszel_manifest(hub, agent):
    # GitHub, Compose and the running containers need not list services in the same order.
    return (
        "services:\n"
        f"  beszel-agent:\n    image: henrygd/beszel-agent:{agent}\n"
        f"  beszel:\n    image: henrygd/beszel:{hub}\n"
    )


def miniflux_manifest(db="17.9-alpine", *, dump=None, app="2.9.9"):
    return (
        "services:\n"
        f"  db-dump:\n    image: postgres:{dump or db}\n"
        f"  miniflux:\n    image: miniflux/miniflux:{app}\n"
        f"  db:\n    image: postgres:{db}\n"
    )


CURL = """#!/bin/sh
set -eu
case "$*" in
    *https://raw.githubusercontent.com/example/homelab/master/"${PWD##*/}"/compose.yaml) ;;
    *) exit 2 ;;
esac
while [ "$1" != --output ]; do shift; done
echo request >> ../requests
printf '%s' "$BODY" > "$2"
echo "${HTTP:-200}"
exit "${CURL_CODE:-0}"
"""

DOCKER = """#!/bin/sh
set -eu
stack=${PWD##*/}
beszel="compose -p beszel -f compose.yaml -f compose.override.yaml --env-file .env"
miniflux="compose -p miniflux -f compose.yaml --env-file .env"
case "$*" in
    "exec quiesce /quiesce status --socket /run/quiesce/control.sock --json")
        echo status >> ../checks
        echo "$QUIESCE_STATUS"
        exit "${QUIESCE_CODE:-0}" ;;
    "inspect "*" beszel-agent") echo "$stack ${AGENT_SERVICE:-beszel-agent} $AGENT_CURRENT" ;;
    "inspect "*" miniflux-db-dump") echo "$stack ${DUMP_SERVICE:-db-dump} $DUMP_CURRENT" ;;
    "inspect "*" miniflux-db") echo "$stack db $DB_CURRENT" ;;
    "inspect "*" $stack") echo "$stack $stack $CURRENT" ;;
    "$beszel config --services"|"$miniflux config --services") echo "$SERVICES" ;;
    "$miniflux config --no-interpolate --no-env-resolution")
        echo config >> ../models
        printf '%s' "$LOCAL_CONFIG"
        exit "${MODEL_CODE:-0}" ;;
    "$miniflux config --images"*) exit 2 ;;
    "$beszel config --images beszel-agent") echo "$AGENT_BASE" ;;
    "$beszel config --images beszel") echo "$BASE" ;;
    "compose -p $stack -f compose.yaml --env-file .env config --images") echo "$BASE" ;;
    *" config --images"*|*" config --services"*) exit 2 ;;
    "compose "*)
        echo "$*" >> ../calls
        case "$*" in *" -f - "*) cat >> ../overlays ;; esac
        case "$*" in *" config "*) echo "name: $stack" ;; esac
        case "$*" in *" up -d") echo "${COMPOSE_REMOVE_ORPHANS:-unset}" >> ../orphans ;; esac
        exit "${COMPOSE_CODE:-0}" ;;
    *) exit 2 ;;
esac
"""


class KomodoImageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.stack = self.root / "gatus"
        self.stack.mkdir()
        (self.stack / "compose.yaml").write_text(manifest("v5.9.0"))
        (self.stack / ".env").write_text("DATA_DIR=/srv/gatus\n")
        for name, program in (("curl", CURL), ("docker", DOCKER)):
            path = self.root / name
            path.write_text(program)
            path.chmod(0o700)
        self.env = {
            "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "PERIPHERY_ROOT_DIRECTORY": str(self.root),
            "BASE": IMAGE + "v5.9.0",
            "CURRENT": IMAGE + "v5.9.0",
            "BODY": manifest("v5.10.0"),
        }
        self.state = self.root / ".gatus-update"
        self.calls = self.root / "calls"

    def step(self, action, *, ok=True, stack="gatus", quiesce=False, **overrides):
        project = self.root / stack
        if not project.exists():
            project.mkdir()
            (project / "compose.yaml").write_text("services: {}\n")
            (project / ".env").write_text("HEARTBEAT_TOKEN=private-marker\n")
            if stack == "beszel":
                (project / "compose.override.yaml").write_text("services: {}\n")
        compose = BESZEL if stack == "beszel" else COMPOSE.replace("gatus", stack)
        args = ["preview"] if action == "preview" else (compose + " " + action).split()
        if quiesce:
            args.insert(0, "--quiesce")
        result = subprocess.run(
            ["bash", SCRIPT, "example/homelab", *args],
            cwd=project,
            env=self.env | overrides,
            text=True,
            capture_output=True,
        )
        self.assertNotIn("private-marker", result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def beszel(self, action, **overrides):
        defaults = {
            "BASE": "henrygd/beszel:0.21.2",
            "CURRENT": "henrygd/beszel:0.21.2",
            "AGENT_BASE": "henrygd/beszel-agent:0.21.2",
            "AGENT_CURRENT": "henrygd/beszel-agent:0.21.2",
            "SERVICES": "beszel\nbeszel-agent",
            "BODY": beszel_manifest("0.22.0", "0.22.0"),
            "QUIESCE_STATUS": '{"phase":"idle"}',
        }
        return self.step(action, stack="beszel", **(defaults | overrides))

    def miniflux(self, action, **overrides):
        defaults = {
            "LOCAL_CONFIG": miniflux_manifest(),
            "CURRENT": "miniflux/miniflux:2.9.9",
            "DB_CURRENT": "postgres:17.9-alpine",
            "DUMP_CURRENT": "postgres:17.9-alpine",
            "SERVICES": "db\nminiflux\ndb-dump",
            "BODY": miniflux_manifest("17.10-alpine", app="2.10.0"),
            "QUIESCE_STATUS": '{"phase":"idle"}',
        }
        return self.step(action, stack="miniflux", **(defaults | overrides))

    def rtorrent(
        self,
        action,
        *,
        base="5.3.25-0.16.28",
        current=None,
        remote="5.3.26-0.16.29",
        **overrides,
    ):
        defaults = {
            "BASE": RTORRENT + base,
            "CURRENT": RTORRENT + (current or base),
            "BODY": f"services:\n  rtorrent:\n    image: {RTORRENT}{remote}\n",
            "QUIESCE_STATUS": '{"phase":"idle"}',
        }
        return self.step(action, stack="rtorrent", **(defaults | overrides))

    def test_rtorrent_compares_both_component_versions_numerically(self):
        for tag in ("5.3.10-0.16.9", "5.3.9-0.16.10", "5.3.10-0.16.10"):
            with self.subTest(tag=tag):
                result = self.rtorrent("preview", base="5.3.9-0.16.9", remote=tag)
                self.assertIn(f"selected {tag}", result.stdout)
                line = (self.root / "overlays").read_text().splitlines()[-1]
                self.assertEqual(
                    json.loads(line),
                    {"services": {"rtorrent": {"image": RTORRENT + tag}}},
                )

    def test_rtorrent_pins_the_published_pair_and_checks_idle_before_up(self):
        result = self.rtorrent("config", quiesce=True)
        self.assertEqual(result.stdout, "name: rtorrent\n")
        self.rtorrent(PULL, quiesce=True, remote="5.3.27-0.16.30")
        self.assertFalse((self.root / "checks").exists())
        self.rtorrent(
            UP, quiesce=True, remote="5.3.28-0.16.31", COMPOSE_REMOVE_ORPHANS="1"
        )
        self.assertEqual((self.root / "checks").read_text(), "status\n")
        self.assertEqual((self.root / "orphans").read_text(), "0\n")
        self.assertEqual((self.root / "requests").read_text(), "request\n")
        overlays = (self.root / "overlays").read_text().splitlines()
        expected = {"services": {"rtorrent": {"image": RTORRENT + "5.3.26-0.16.29"}}}
        self.assertEqual([json.loads(line) for line in overlays], [expected] * 3)

    def test_rtorrent_rechecks_each_component_before_pull_and_up(self):
        for phase in (PULL, UP):
            for tag in ("5.3.27-0.16.28", "5.3.25-0.16.30"):
                for source in ("BASE", "CURRENT"):
                    with self.subTest(phase=phase, source=source, tag=tag):
                        self.rtorrent("config")
                        if phase == UP:
                            self.rtorrent(PULL)
                        before = self.calls.read_text()
                        self.rtorrent(phase, ok=False, **{source: RTORRENT + tag})
                        self.assertEqual(self.calls.read_text(), before)

    def test_rtorrent_requires_idle_quiesce_when_guarded(self):
        for change in ({"QUIESCE_STATUS": '{"phase":"active"}'}, {"QUIESCE_CODE": "1"}):
            with self.subTest(change=change):
                self.rtorrent("config", quiesce=True)
                self.rtorrent(PULL, quiesce=True)
                self.rtorrent(UP, quiesce=True, ok=False, **change)
                self.assertNotIn("up -d", self.calls.read_text())

    def test_only_rtorrent_accepts_a_clean_404_without_downgrading(self):
        result = self.rtorrent("preview", HTTP="404")
        self.assertIn("GitHub missing (404)", result.stdout)
        self.assertIn("selected 5.3.25-0.16.28", result.stdout)
        self.assertFalse((self.root / "overlays").exists())
        for code in ("18", "28", "56", "60", "92"):
            with self.subTest(code=code):
                self.rtorrent("config", HTTP="404", CURL_CODE=code, ok=False)
        for installed in ("5.3.26-0.16.28", "5.3.25-0.16.29"):
            self.rtorrent("config", HTTP="404", current=installed, ok=False)
        for stack, image in (
            ("notify", "caronc/apprise:2.4.0"),
            ("cloud-sync", "rclone/rclone:1.9.9"),
        ):
            self.step(
                "preview", stack=stack, CURRENT=image, BASE=image, HTTP="404", ok=False
            )
        self.beszel("preview", HTTP="404", ok=False)
        self.miniflux("preview", HTTP="404", ok=False)

    def test_rtorrent_skips_a_conflict_without_combining_components(self):
        for tag in (
            "5.3.26-0.16.27",
            "5.3.24-0.16.29",
            "5.4.0-0.15.99",
            "5.2.99-0.17.0",
        ):
            with self.subTest(tag=tag):
                result = self.rtorrent("preview", remote=tag)
                self.assertIn(f"GitHub {tag} (ignored)", result.stdout)
                self.assertIn("selected 5.3.25-0.16.28", result.stdout)
                for installed in ("5.3.26-0.16.28", "5.3.25-0.16.29"):
                    self.rtorrent("config", remote=tag, current=installed, ok=False)
        self.assertFalse((self.root / "overlays").exists())

    def test_rtorrent_rejects_malformed_pairs_at_every_source(self):
        for tag in (
            "5.3.26",
            "5.3.26-0.16",
            "5.3.26-1.0.0",
            "5.3-0.16.29",
            "5.03.26-0.16.29",
            "5.3.26-0.16.029",
            "5.3.26-0.16.29-rc",
            "5.3.26-0.16.29; echo private-marker",
        ):
            for source in ("base", "current", "remote"):
                with self.subTest(source=source, tag=tag):
                    self.rtorrent("config", ok=False, **{source: tag})
        self.assertFalse(self.calls.exists())

    def test_miniflux_pins_one_postgres_pair_and_checks_idle_at_startup(self):
        result = self.miniflux("config", quiesce=True)
        self.assertEqual(result.stdout, "name: miniflux\n")
        self.miniflux(PULL, quiesce=True, HTTP="404")
        self.assertFalse((self.root / "checks").exists())
        self.miniflux(UP, quiesce=True, HTTP="404", COMPOSE_REMOVE_ORPHANS="1")
        self.assertEqual((self.root / "checks").read_text(), "status\n")
        self.assertEqual((self.root / "orphans").read_text(), "0\n")
        self.assertEqual((self.root / "requests").read_text(), "request\n")
        self.assertEqual((self.root / "models").read_text(), "config\n" * 3)
        prefix = "compose -p miniflux -f compose.yaml -f - --env-file .env"
        self.assertEqual(
            self.calls.read_text().splitlines(),
            [
                f"{prefix} {step}"
                for step in ("config --no-interpolate --no-env-resolution", PULL, UP)
            ],
        )
        expected = {
            "services": {
                "miniflux": {"image": "miniflux/miniflux:2.10.0"},
                "db": {"image": "postgres:17.10-alpine"},
                "db-dump": {"image": "postgres:17.10-alpine"},
            }
        }
        overlays = (self.root / "overlays").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in overlays], [expected] * 3)

    def test_miniflux_ignores_floating_or_different_postgres_major(self):
        for tag in ("16-alpine", "17-alpine", "16.10-alpine", "18.1-alpine"):
            with self.subTest(tag=tag):
                result = self.miniflux("preview", BODY=miniflux_manifest(tag))
                for service in ("db", "db-dump"):
                    self.assertIn(
                        f"{service}: deployed 17.9-alpine, GitHub {tag} (ignored), "
                        "installed 17.9-alpine, selected 17.9-alpine",
                        result.stdout.splitlines(),
                    )
        self.assertFalse((self.root / "overlays").exists())

    def test_miniflux_keeps_a_newer_installed_pair_only_for_ignored_github_tags(self):
        live = {
            "DB_CURRENT": "postgres:17.10-alpine",
            "DUMP_CURRENT": "postgres:17.10-alpine",
        }
        for tag in ("17-alpine", "16.2-alpine", "18.0-alpine"):
            with self.subTest(tag=tag):
                result = self.miniflux(
                    "preview", BODY=miniflux_manifest(tag, app="2.10.0"), **live
                )
                self.assertIn("selected 2.10.0", result.stdout)
                self.assertEqual(
                    result.stdout.count(
                        "installed 17.10-alpine, selected 17.10-alpine"
                    ),
                    2,
                )
        for tag in ("17.9-alpine", "17.8-alpine"):
            self.miniflux(
                "config", BODY=miniflux_manifest(tag, app="2.10.0"), ok=False, **live
            )
        self.miniflux("config", HTTP="503", ok=False, **live)

    def test_miniflux_keeps_newer_deployed_minor_without_overlay(self):
        config = self.miniflux("config", BODY=miniflux_manifest("17.8-alpine"))
        self.assertEqual(config.stdout, miniflux_manifest())
        self.miniflux(PULL)
        self.miniflux(UP, QUIESCE_CODE="1")
        self.assertFalse((self.root / "overlays").exists())
        self.assertFalse((self.root / "checks").exists())

    def test_miniflux_and_postgres_can_update_independently(self):
        for remote, app, db in (
            (miniflux_manifest("18.0-alpine", app="2.10.0"), "2.10.0", "17.9-alpine"),
            (miniflux_manifest("17.10-alpine", app="2.10"), "2.9.9", "17.10-alpine"),
        ):
            self.miniflux("preview", BODY=remote)
            line = (self.root / "overlays").read_text().splitlines()[-1]
            self.assertEqual(
                json.loads(line)["services"],
                {
                    "miniflux": {"image": f"miniflux/miniflux:{app}"},
                    "db": {"image": f"postgres:{db}"},
                    "db-dump": {"image": f"postgres:{db}"},
                },
            )

    def test_miniflux_rejects_mismatched_pairs_even_when_selection_would_match(self):
        for mismatch in (
            {"LOCAL_CONFIG": miniflux_manifest("17.8-alpine", dump="17.9-alpine")},
            {"DUMP_CURRENT": "postgres:17.8-alpine"},
            {"BODY": miniflux_manifest("17.8-alpine", dump="17.7-alpine")},
            {"BODY": miniflux_manifest("16-alpine", dump="18.1-alpine")},
        ):
            with self.subTest(mismatch=mismatch):
                self.miniflux("config", ok=False, **mismatch)
                self.assertFalse((self.root / ".miniflux-update").exists())
                self.assertFalse((self.root / "overlays").exists())

    def test_miniflux_requires_exact_local_and_live_postgres_and_valid_services(self):
        for tag in (
            "17.10",
            "17.10.1-alpine",
            "17.10-alpine3.22",
            "17.10-bookworm",
            "17.09-alpine",
        ):
            with self.subTest(tag=tag):
                self.miniflux("config", BODY=miniflux_manifest(tag), ok=False)
        for bad in (
            {"MODEL_CODE": "1"},
            {"SERVICES": "miniflux\ndb"},
            {"SERVICES": "miniflux\ndb\ndb-dump\nother"},
            {"LOCAL_CONFIG": miniflux_manifest("17-alpine")},
            {"LOCAL_CONFIG": miniflux_manifest("18.0-alpine")},
            {"DUMP_SERVICE": "db"},
            {"BODY": miniflux_manifest().replace("postgres:", "other/postgres:")},
            {"BODY": miniflux_manifest(app="2.10.0-rc")},
            {"BODY": miniflux_manifest(app="2.10.0-alpine")},
        ):
            with self.subTest(bad=bad):
                self.miniflux("config", ok=False, **bad)
        for tag in ("17-alpine", "16.1-alpine", "17.11-alpine"):
            image = f"postgres:{tag}"
            with self.subTest(installed=tag):
                self.miniflux("config", DB_CURRENT=image, DUMP_CURRENT=image, ok=False)

    def test_miniflux_rechecks_quiesce_and_live_postgres_before_up(self):
        for change in (
            {"QUIESCE_STATUS": '{"phase":"active"}'},
            {"QUIESCE_CODE": "1"},
            {"DUMP_CURRENT": "postgres:17.8-alpine"},
            {
                "DB_CURRENT": "postgres:17.11-alpine",
                "DUMP_CURRENT": "postgres:17.11-alpine",
            },
        ):
            with self.subTest(change=change):
                self.miniflux("config", quiesce=True)
                self.miniflux(PULL, quiesce=True)
                self.miniflux(UP, quiesce=True, ok=False, **change)
                self.assertNotIn("up -d", self.calls.read_text())

    def test_beszel_pins_both_images_in_one_overlay_and_checks_idle_before_up(self):
        checks = self.root / "checks"
        result = self.beszel("config", quiesce=True)
        self.assertEqual(result.stdout, "name: beszel\n")
        self.beszel(PULL, quiesce=True, HTTP="404")
        self.assertFalse(checks.exists())
        self.beszel(UP, quiesce=True, HTTP="404", COMPOSE_REMOVE_ORPHANS="1")
        self.assertEqual(checks.read_text(), "status\n")
        self.assertEqual((self.root / "orphans").read_text(), "0\n")
        self.assertEqual((self.root / "requests").read_text(), "request\n")
        prefix = "compose -p beszel -f compose.yaml -f compose.override.yaml -f - --env-file .env"
        self.assertEqual(
            self.calls.read_text().splitlines(),
            [
                f"{prefix} {step}"
                for step in ("config --no-interpolate --no-env-resolution", PULL, UP)
            ],
        )
        expected = {
            "services": {
                "beszel": {"image": "henrygd/beszel:0.22.0"},
                "beszel-agent": {"image": "henrygd/beszel-agent:0.22.0"},
            }
        }
        overlays = (self.root / "overlays").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in overlays], [expected] * 3)

    def test_beszel_updates_one_service_while_ignoring_the_other_short_tag(self):
        expected = []
        for hub, agent, selected_hub, selected_agent in (
            ("0.22", "0.22.1", "0.21.2", "0.22.1"),
            ("0.22.1", "0.22", "0.22.1", "0.21.2"),
        ):
            result = self.beszel("config", BODY=beszel_manifest(hub, agent))
            self.assertIn("GitHub 0.22 (ignored)", result.stderr)
            self.beszel(PULL)
            self.beszel(UP)
            services = {
                "beszel": {"image": f"henrygd/beszel:{selected_hub}"},
                "beszel-agent": {"image": f"henrygd/beszel-agent:{selected_agent}"},
            }
            expected.extend([{"services": services}] * 3)
        overlays = (self.root / "overlays").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in overlays], expected)

    def test_beszel_ignores_short_tags_and_skips_unnecessary_overlay_and_guard(self):
        result = self.beszel(
            "preview", quiesce=True, BODY=beszel_manifest("0.21", "0.21")
        )
        self.assertCountEqual(
            result.stdout.splitlines(),
            [
                f"{service}: deployed 0.21.2, GitHub 0.21 (ignored), installed 0.21.2, selected 0.21.2"
                for service in ("beszel", "beszel-agent")
            ],
        )
        for action in ("config", PULL, UP):
            self.beszel(action, BODY=beszel_manifest("0.21.2", "0.21.2"))
        self.assertFalse((self.root / "overlays").exists())
        self.assertFalse((self.root / "checks").exists())

    def test_beszel_requires_exact_idle_response_and_successful_quiesce_call(self):
        for reply in (
            {"QUIESCE_STATUS": '{"phase":"active"}'},
            {"QUIESCE_STATUS": '{"phase":"idle","extra":true}'},
            {"QUIESCE_STATUS": "private-marker"},
            {"QUIESCE_CODE": "1"},
        ):
            with self.subTest(reply=reply):
                self.beszel("config", quiesce=True)
                self.beszel(PULL, quiesce=True)
                self.beszel(UP, quiesce=True, ok=False, **reply)
                self.assertNotIn("up -d", self.calls.read_text())

    def test_beszel_rejects_unexpected_services_and_wrong_images(self):
        body = beszel_manifest("0.22.0", "0.22.0")
        for bad in (
            {"BODY": body.replace("henrygd/beszel-agent:", "henrygd/beszel:")},
            {"BODY": body.replace("  beszel-agent:", "  beszel:")},
            {"BODY": body.split("  beszel:")[0]},
            {"BODY": beszel_manifest("0.22.0", "0.22.0-rc")},
            {"SERVICES": "beszel\nbeszel-agent\nother"},
            {"SERVICES": "beszel\nbeszel"},
            {"AGENT_BASE": "other/beszel-agent:0.21.2"},
            {"AGENT_SERVICE": "beszel"},
            {"AGENT_CURRENT": "henrygd/beszel:0.21.2"},
            {"AGENT_CURRENT": "henrygd/beszel-agent:0.23.0"},
        ):
            with self.subTest(bad=bad):
                self.beszel("config", ok=False, **bad)
                self.assertFalse(self.calls.exists())

    def test_beszel_selection_covers_both_compose_files_and_env(self):
        for name in ("compose.yaml", "compose.override.yaml", ".env"):
            with self.subTest(name=name):
                self.beszel("config")
                path = self.root / "beszel" / name
                path.write_text(path.read_text() + "# changed\n")
                self.beszel(PULL, ok=False)
                self.assertNotIn("pull", self.calls.read_text())

    def test_beszel_cannot_drop_quiesce_or_roll_back_agent_at_startup(self):
        for change in (
            {"quiesce": False},
            {"quiesce": True, "AGENT_CURRENT": "henrygd/beszel-agent:0.23.0"},
        ):
            with self.subTest(change=change):
                self.beszel("config", quiesce=True)
                self.beszel(PULL, quiesce=True)
                self.beszel(UP, ok=False, **change)
                self.assertNotIn("up -d", self.calls.read_text())

    def test_interleaved_updates_keep_each_image_and_selection_separate(self):
        inputs = {}
        self.step("config")
        for stack, image in (
            ("notify", "caronc/apprise"),
            ("cloud-sync", "rclone/rclone"),
        ):
            data = dict(stack=stack, CURRENT=image + ":1.9.9", BASE=image + ":1.9.9")
            inputs[stack] = data
            body = f"services:\n  {stack}:\n    image: {image}:1.10.0\n"
            for bad in (
                body.replace(image, "other/image"),
                body.replace(stack, "gatus"),
                body.replace("1.10.0", "v1.10.0"),
                body.replace("1.10.0", "1.10.0-rc"),
            ):
                self.step("preview", **data, BODY=bad, ok=False)
            result = self.step("config", **data, BODY=body)
            self.assertEqual(result.stdout, f"name: {stack}\n")
            self.assertIn("selected 1.10.0", result.stderr)
            self.assertTrue((self.root / f".{stack}-update").is_file())
        for phase in (PULL, UP):
            self.step(phase)
            for options in inputs.values():
                self.step(phase, **options)
        self.assertFalse(list(self.root.glob(".*-update")))
        models = [
            json.loads(line)["services"]
            for line in (self.root / "overlays").read_text().splitlines()
        ]
        self.assertEqual(
            models,
            [
                {"gatus": {"image": "twinproduction/gatus:v5.10.0"}},
                {"notify": {"image": "caronc/apprise:1.10.0"}},
                {"cloud-sync": {"image": "rclone/rclone:1.10.0"}},
            ]
            * 3,
        )

    def test_python_and_shell_accept_the_same_images_as_the_manifests(self):
        checker = runpy.run_path(str(SCRIPT.with_name("komodo_check.py")))
        images = checker["IMAGES"]
        self.assertEqual(
            set(images),
            {"gatus", "notify", "cloud-sync", "beszel", "miniflux", "rtorrent"},
        )
        for name, services in images.items():
            with self.subTest(stack=name):
                manifest = (SCRIPT.parents[1] / name / "compose.yaml").read_text()
                declared = dict(
                    re.findall(r"^  ([a-z0-9-]+):\n    image: (\S+)$", manifest, re.M)
                )
                self.assertEqual(declared.keys(), services.keys())
                values = {
                    "stack": name,
                    "BODY": manifest,
                    "SERVICES": "\n".join(declared),
                    "LOCAL_CONFIG": manifest,
                }
                for service in services:
                    image = declared[service]
                    self.assertTrue(checker["image_version"](name, service, image))
                    key = {
                        "beszel-agent": "AGENT_",
                        "db": "DB_",
                        "db-dump": "DUMP_",
                    }.get(service, "")
                    values[key + "CURRENT"] = image
                    if name != "miniflux":
                        values[key + "BASE"] = image
                result = self.step("preview", **values)
                # preview_image consumes the Bash output in policy order.
                self.assertEqual(
                    [line.partition(":")[0] for line in result.stdout.splitlines()],
                    list(services),
                )
                if name not in checker["QUIESCE_GUARD"]:
                    self.step("preview", **values, quiesce=True, ok=False)
                    continue
                self.step("config", **values, quiesce=True)
                self.step(PULL, **values, quiesce=True)
                blocked = self.step(
                    UP,
                    **values,
                    quiesce=True,
                    ok=False,
                    QUIESCE_STATUS='{"phase":"active"}',
                )
                self.assertIn("Cannot confirm Quiesce is idle", blocked.stderr)
                self.assertNotIn("up -d", self.calls.read_text())

    def test_numeric_tag_is_pinned_across_config_pull_and_up(self):
        body = manifest("v5.10.0") + "    command: private-marker\n"
        result = self.step("config", BODY=body)
        self.assertEqual(result.stdout, "name: gatus\n")
        self.assertIn("selected v5.10.0", result.stderr)
        self.step(PULL, BODY=manifest("v5.11.0"))
        self.step(UP, HTTP="404")
        self.assertEqual((self.root / "requests").read_text(), "request\n")
        self.assertEqual(
            self.calls.read_text().splitlines(),
            [
                f"compose -p gatus -f compose.yaml -f - --env-file .env {args}"
                for args in ("config --no-interpolate --no-env-resolution", PULL, UP)
            ],
        )
        overlays = (self.root / "overlays").read_text().splitlines()
        expected = {"services": {"gatus": {"image": IMAGE + "v5.10.0"}}}
        self.assertEqual([json.loads(line) for line in overlays], [expected] * 3)
        self.assertFalse(self.state.exists())

    def test_short_github_tag_is_reported_but_never_selected_or_installed(self):
        for stack, image, base, short in (
            ("cloud-sync", "rclone/rclone", "1.76.1", "1.76"),
            ("notify", "caronc/apprise", "2.4.0", "2.2"),
            ("notify", "caronc/apprise", "2.4.0", "3.0"),
        ):
            with self.subTest(stack=stack, short=short):
                settings = dict(
                    stack=stack,
                    BASE=f"{image}:{base}",
                    BODY=f"services:\n  {stack}:\n    image: {image}:{short}\n",
                )
                result = self.step("preview", **settings, CURRENT=f"{image}:{base}")
                self.assertIn(f"GitHub {short} (ignored)", result.stdout)
                self.assertIn(f"selected {base}", result.stdout)
                self.step("config", **settings, CURRENT=f"{image}:9.0.0", ok=False)
                self.step("config", **settings, CURRENT=f"{image}:{short}", ok=False)
                self.step("config", **settings, CURRENT=f"{image}:{base}")
                self.step(PULL, **settings, CURRENT=f"{image}:{base}")
                self.step(UP, **settings, CURRENT=f"{image}:{base}")
        self.assertFalse((self.root / "overlays").exists())

    def test_preview_keeps_pending_choice_and_never_uses_an_older_tag(self):
        self.step("config")
        pending = self.state.read_bytes()
        for tag in ("v5.8.0", "v5.9.0"):
            result = self.step("preview", BODY=manifest(tag))
            self.assertEqual(
                result.stdout,
                f"gatus: deployed v5.9.0, GitHub {tag}, installed v5.9.0, selected v5.9.0\n",
            )
            self.assertNotIn(" -f - ", self.calls.read_text().splitlines()[-1])
        failed = self.step("preview", COMPOSE_CODE="1", ok=False)
        self.assertEqual(failed.stdout, "")
        self.assertEqual(self.state.read_bytes(), pending)
        self.step(PULL)

    def test_transient_failure_falls_back_only_if_safe(self):
        for failure in (
            {"HTTP": "503"},
            {"HTTP": "408"},
            {"HTTP": "429"},
            {"CURL_CODE": "28", "HTTP": "000"},
            {"CURL_CODE": "28", "HTTP": "408"},
            {"CURL_CODE": "18", "HTTP": "429"},
        ):
            with self.subTest(failure=failure):
                result = self.step("preview", **failure)
                self.assertIn("GitHub unavailable", result.stderr)
                self.assertIn("selected v5.9.0", result.stdout)
                refused = self.step(
                    "preview", CURRENT=IMAGE + "v5.10.0", ok=False, **failure
                )
                self.assertIn("downgrade", refused.stderr)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.root / "overlays").exists())

    def test_rejects_bad_responses_and_wrong_images_before_compose(self):
        for case in (
            {"HTTP": "404"},
            {"HTTP": "404", "CURL_CODE": "28"},
            {"HTTP": "403", "CURL_CODE": "18"},
            {"CURL_CODE": "60"},
            {"CURL_CODE": "63"},
            {"BODY": "private-marker"},
            {"BODY": manifest("v5.10.0") + "services:\n  other:\n    build: .\n"},
            {"BODY": manifest("v5.10.0") + "  gatus:\n    restart: always\n"},
            {"BODY": manifest("v5.10.0") + "    image: other/gatus:v5.10.0\n"},
            {"BODY": manifest("v5.10.0").replace(IMAGE, "other/gatus:")},
            {"BODY": manifest("v5.10.0; echo private-marker")},
            {"BODY": manifest("v05.10.0")},
            {"BODY": manifest("v5.10.0-rc1")},
            {"BASE": "other/gatus:v5.9.0"},
            {"CURRENT": "other/gatus:v5.9.0"},
        ):
            with self.subTest(case=case):
                self.step("config", ok=False, **case)
                self.assertFalse(self.state.exists())
                self.assertFalse(self.calls.exists())

    def test_failed_config_invalidates_the_previous_selection(self):
        self.step("config")
        self.step("config", CURRENT="other/gatus:v5.9.0", ok=False)
        self.step(PULL, ok=False)
        self.assertNotIn("pull", self.calls.read_text())

    def test_upgrade_between_pull_and_up_blocks_downgrade(self):
        self.step("config", CURRENT=IMAGE + "v5.10.0")
        self.step(PULL)
        refused = self.step(UP, CURRENT=IMAGE + "v5.11.0", ok=False)
        self.assertIn("downgrade", refused.stderr)
        self.assertNotIn("up -d", self.calls.read_text())
        self.assertFalse(self.state.exists())

    def test_requires_full_procedure_and_unchanged_inputs(self):
        for action in (UP, PULL, "up -d gatus", "pull", "down"):
            with self.subTest(action=action):
                self.step(action, ok=False)
        self.assertFalse(self.calls.exists())
        self.step("config")
        self.step(UP, ok=False)
        (self.stack / ".env").write_text("DATA_DIR=/srv/other\n")
        self.step(PULL, ok=False)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)
        self.step("config")
        self.step(PULL, COMPOSE_CODE="1", ok=False)
        self.step(UP, ok=False)
        self.assertNotIn("up -d", self.calls.read_text())
