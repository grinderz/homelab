"""Exercise the Komodo preflight in a local POSIX shell without Docker."""

import io
import json
import runpy
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
module = runpy.run_path(str(ROOT / "scripts/komodo_check.py"))
AGENT = "c" * 64
SERVICES = f"db {'a' * 64}\napp {'b' * 64}"
RTORRENT = "crazymax/rtorrent-rutorrent:"
UPGRADES = {
    "gatus": ("twinproduction/gatus:v5.9.0", "twinproduction/gatus:v5.10.0"),
    "notify": ("caronc/apprise:1.9.0", "caronc/apprise:1.10.0"),
    "cloud-sync": ("rclone/rclone:1.9.0", "rclone/rclone:1.10.0"),
    "rtorrent": (RTORRENT + "5.3.25-0.16.28", RTORRENT + "5.3.26-0.16.29"),
}

DOCKER = """
docker() {
    ids="one two"
    case "$PWD" in
        */gatus) name=gatus; files="-f compose.yaml"; ids=one ;;
        */notify) name=notify; files="-f compose.yaml"; ids=one ;;
        */cloud-sync) name=cloud-sync; files="-f compose.yaml"; ids=one ;;
        */rtorrent) name=rtorrent; files="-f compose.yaml"; ids=one ;;
        */miniflux) name=miniflux; files="-f compose.yaml"; ids="one two three" ;;
        */beszel) name=beszel; files="-f compose.yaml -f compose.override.yaml" ;;
        */backrest) name=backrest; files="-f compose.yaml -f compose.override.yaml" ;;
        *) exit 1 ;;
    esac
    case "$*" in
        "inspect --format $IMAGE_FILES one") echo "$name $LIVE_FILES $IMAGE" ;;
        "inspect --format $IMAGE_FILES $ids") echo "$INSPECT" ;;
        "compose -p $name -f compose.yaml --env-file .env config --images") echo "$BASE" ;;
        "compose -p beszel $files --env-file .env config --images beszel") echo "$BASE" ;;
        "compose -p beszel $files --env-file .env config --images beszel-agent") echo "$BASE_AGENT" ;;
        "compose -p miniflux $files --env-file .env config --images miniflux") echo "$BASE_APP" ;;
        "compose -p miniflux $files --env-file .env config --images db") echo "$BASE_DB" ;;
        "compose -p miniflux $files --env-file .env config --images db-dump") echo "$BASE_DUMP" ;;
        "compose -p $name $files -f - --env-file .env config --hash *")
            read -r model && [ "$model" = "$MODEL" ] || exit 1
            echo "$HOST_HASHES" ;;
        "exec -i -w $PWD $AGENT docker compose -p $name $files -f - --env-file .env config --hash *")
            read -r model && [ "$model" = "$MODEL" ] || exit 1
            echo "$AGENT_HASHES" ;;
        "compose config --hash *") [ -z "$MODEL" ] || exit 1; echo "$HOST_HASHES" ;;
        "exec -w $PWD $AGENT docker compose -p $name $files --env-file .env config --hash *")
            [ -z "$MODEL" ] || exit 1
            echo "$AGENT_HASHES" ;;
        "ps -q --no-trunc --filter label=com.docker.compose.project=$name") echo "$ids" ;;
        "inspect --format $LABELS $ids") echo "$LIVE_HASHES" ;;
        *) exit 1 ;;
    esac
}
"""


class ProjectTest(unittest.TestCase):
    def setUp(self):
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.names = ("notify", "beszel", "backrest")
        for name in self.names:
            path = self.root / name
            path.mkdir()
            if name != "notify":
                (path / "compose.override.yaml").touch()
        self.mounts = [
            self.mount("notify"),
            self.mount("beszel"),
            self.mount("backrest"),
            self.mount("backrest/bin", writable=True),
            self.mount("/var/run/docker.sock", writable=True),
        ]
        self.env = dict(
            PATH="/nonexistent",
            AGENT=AGENT,
            HOST_HASHES=SERVICES,
            AGENT_HASHES="\n".join(reversed(SERVICES.splitlines())),
            LIVE_HASHES=SERVICES,
            LABELS=module["LABELS"],
            IMAGE_FILES=module["IMAGE_FILES"],
            MODEL="",
        )

    def mount(self, path, writable=False):
        path = str(self.root / path)
        return dict(Type="bind", Source=path, Destination=path, RW=writable)

    def check(self, mounts=None, image_sources=None):
        def capture(command):
            if command == "docker inspect --format '{{json .Mounts}}' " + AGENT:
                return json.dumps(self.mounts if mounts is None else mounts).encode()
            result = subprocess.run(
                ["/bin/sh", "-c", DOCKER + command], env=self.env, capture_output=True
            )
            if result.returncode:
                raise SystemExit("Shell check failed")
            return result.stdout

        module["check_projects"](
            capture, str(self.root), self.names, AGENT, image_sources
        )

    def test_explicit_files_and_hashes_match_in_any_order(self):
        self.check()

    def select_project(self, name):
        self.names = (name,)
        (self.root / name).mkdir(exist_ok=True)
        self.mounts = [self.mount(name)]
        hashes = f"{name} {'b' * 64}"
        base, image = UPGRADES[name]
        self.env.update(
            LIVE_FILES=f"{self.root}/{name}/compose.yaml,-",
            BASE=base,
            IMAGE=image,
            MODEL=json.dumps(
                {"services": {name: {"image": image}}}, separators=(",", ":")
            ),
            HOST_HASHES=hashes,
            AGENT_HASHES=hashes,
            LIVE_HASHES=hashes,
        )

    def test_stdin_only_allows_an_image_change(self):
        for name in UPGRADES:
            with self.subTest(name=name):
                self.select_project(name)
                self.check(image_sources={name: "example/lab"})
                # Another change, e.g. a port, leaves a different live hash
                # despite having the same image and file labels.
                self.env["LIVE_HASHES"] = f"{name} {'a' * 64}"
                with self.assertRaisesRegex(
                    SystemExit, "Compose configuration differs"
                ):
                    self.check(image_sources={name: "example/lab"})

    def test_autostart_warning_depends_on_actual_drift_not_stdin_label(self):
        self.select_project("gatus")
        sources = {"gatus": "example/lab"}
        self.check(image_sources=sources)
        warning = self.errors.getvalue()
        self.assertIn("autostart", warning)
        self.assertIn("STACK=gatus", warning)
        self.assertIn(self.env["BASE"], warning)
        self.assertIn(self.env["IMAGE"], warning)
        # A previous stdin label can remain after the file catches up.
        self.env["BASE"] = self.env["IMAGE"]
        self.check(image_sources=sources)
        self.assertEqual(self.errors.getvalue(), warning)

    def test_original_files_after_rollback_and_without_opt_in(self):
        for name in UPGRADES:
            with self.subTest(name=name):
                self.select_project(name)
                self.env.update(
                    LIVE_FILES=f"{self.root}/{name}/compose.yaml",
                    IMAGE=self.env["BASE"],
                    MODEL="",
                )
                self.check(image_sources={name: "example/lab"})
                # An unrelated opt-in must not inspect this project's image.
                del self.env["LIVE_FILES"]
                self.check(
                    image_sources={k: "example/lab" for k in UPGRADES if k != name}
                )
                self.check()

    def test_stdin_requires_the_stack_image_and_exact_tag_prefix(self):
        for name, wrong in (
            ("gatus", "twinproduction/gatus:5.10.0"),
            ("notify", "caronc/apprise:v1.10.0"),
            ("cloud-sync", "rclone/rclone:v1.10.0"),
            ("notify", "rclone/rclone:1.10.0"),
            ("cloud-sync", "caronc/apprise:1.10.0"),
        ):
            for key in ("BASE", "IMAGE"):
                with (
                    self.subTest(name=name, key=key, wrong=wrong),
                    self.assertRaisesRegex(SystemExit, "stable image"),
                ):
                    self.select_project(name)
                    self.env[key] = wrong
                    self.check(image_sources={name: "example/lab"})

    def test_stdin_requires_exact_files_and_stable_versions(self):
        self.select_project("gatus")
        for key, value in (
            ("LIVE_FILES", self.env["LIVE_FILES"] + ",-"),
            ("LIVE_FILES", "/other/gatus/compose.yaml,-"),
            ("BASE", "other/gatus:v5.9.0"),
            ("BASE", self.env["BASE"] + "\n" + self.env["BASE"]),
            ("BASE", "twinproduction/gatus:v5.11.0"),
            ("IMAGE", "other/gatus:v5.10.0"),
            ("IMAGE", "twinproduction/gatus:v5.10.0-rc"),
            ("IMAGE", "twinproduction/gatus:v5.010.0"),
            ("IMAGE", "twinproduction/gatus:v5.10.00"),
            ("IMAGE", "twinproduction/gatus:v" + "1" * 124 + ".0.0"),
        ):
            initial = self.env[key]
            with (
                self.subTest(key=key, value=value),
                self.assertRaisesRegex(SystemExit, "stable image"),
            ):
                self.env[key] = value
                self.check(image_sources={"gatus": "example/lab"})
            self.env[key] = initial

    def test_rtorrent_compares_both_versions_independently(self):
        self.select_project("rtorrent")
        # The installed tag is 5.3.26-0.16.29. Either component may advance.
        for tag in ("5.3.25-0.16.29", "5.3.26-0.16.28", "5.3.9-0.16.9"):
            with self.subTest(tag=tag):
                self.env["BASE"] = RTORRENT + tag
                self.check(image_sources={"rtorrent": "example/lab"})
        for tag in ("5.3.27-0.16.28", "5.3.25-0.16.30"):
            with (
                self.subTest(tag=tag),
                self.assertRaisesRegex(SystemExit, "stable image"),
            ):
                self.env["BASE"] = RTORRENT + tag
                self.check(image_sources={"rtorrent": "example/lab"})

    def test_rtorrent_requires_exact_tags_even_without_stdin(self):
        self.select_project("rtorrent")
        self.env.update(LIVE_FILES=f"{self.root}/rtorrent/compose.yaml", MODEL="")
        with self.assertRaisesRegex(SystemExit, "stable image"):
            self.check(image_sources={"rtorrent": "example/lab"})
        for image in (
            "other/rtorrent-rutorrent:5.3.25-0.16.28",
            RTORRENT + "5.3.25",
            RTORRENT + "5.3-0.16.28",
            RTORRENT + "5.3.25-0.16",
            RTORRENT + "5.03.25-0.16.28",
            RTORRENT + "5.3.25-0.16.028",
            RTORRENT + "5.3.25-0.16.28-rc1",
            RTORRENT + "5.3." + "1" * 117 + "-0.16.28",
        ):
            for key in ("BASE", "IMAGE", "both"):
                with (
                    self.subTest(image=image, key=key),
                    self.assertRaisesRegex(SystemExit, "stable image"),
                ):
                    self.select_project("rtorrent")
                    if key == "both":
                        self.env.update(
                            LIVE_FILES=f"{self.root}/rtorrent/compose.yaml",
                            BASE=image,
                            IMAGE=image,
                            MODEL="",
                        )
                    else:
                        self.env[key] = image
                    self.check(image_sources={"rtorrent": "example/lab"})

    def select_beszel(self, hub=None, agent=None):
        self.names = ("beszel",)
        self.mounts = [self.mount("beszel")]
        directory = self.root / "beszel"
        files = f"{directory}/compose.yaml,{directory}/compose.override.yaml"
        rows, changes = [], {}
        for service, current, base in (
            ("beszel", hub, "0.19.0"),
            ("beszel-agent", agent, "0.21.1"),
        ):
            image = f"henrygd/{service}:{current or base}"
            if current:
                changes[service] = {"image": image}
            paths = files + (",-" if current else "")
            rows.append(f"{service} {paths} {image}")
        hashes = [f"beszel {'a' * 64}", f"beszel-agent {'b' * 64}"]
        self.env.update(
            BASE="henrygd/beszel:0.19.0",
            BASE_AGENT="henrygd/beszel-agent:0.21.1",
            INSPECT="\n".join(reversed(rows)),
            MODEL=json.dumps({"services": changes}, separators=(",", ":"))
            if changes
            else "",
            HOST_HASHES="\n".join(hashes),
            AGENT_HASHES="\n".join(reversed(hashes)),
            LIVE_HASHES="\n".join(hashes),
        )

    def test_beszel_upgrades_services_independently_in_either_order(self):
        for hub, agent in (
            (None, None),
            ("0.20.2", None),
            (None, "0.21.2"),
            ("0.20.2", "0.21.2"),
        ):
            with self.subTest(hub=hub, agent=agent):
                self.select_beszel(hub, agent)
                self.check(image_sources={"beszel": "example/lab"})
                self.env["INSPECT"] = "\n".join(
                    reversed(self.env["INSPECT"].splitlines())
                )
                self.check(image_sources={"beszel": "example/lab"})

    def test_beszel_rejects_unproven_image_changes(self):
        self.select_beszel(agent="0.21.2")
        rows = self.env["INSPECT"]
        for key, value in (
            ("INSPECT", rows.splitlines()[0]),
            ("INSPECT", rows + "\n" + rows.splitlines()[0]),
            ("INSPECT", rows.replace("beszel-agent ", "other ")),
            ("INSPECT", rows.replace("compose.override.yaml,-", "compose.yaml,-")),
            ("INSPECT", rows.replace("henrygd/beszel-agent:", "henrygd/beszel:")),
            ("INSPECT", rows.replace("0.21.2", "v0.21.2")),
            ("INSPECT", rows.replace("0.21.2", "0.21.0")),
            # A newer hub without the stdin label must still match its base.
            ("INSPECT", rows.replace("0.19.0", "0.20.2")),
            ("BASE_AGENT", "henrygd/beszel:0.21.1"),
            ("BASE_AGENT", self.env["BASE_AGENT"] + "\n" + self.env["BASE"]),
        ):
            original = self.env[key]
            with (
                self.subTest(key=key, value=value),
                self.assertRaisesRegex(SystemExit, "stable image"),
            ):
                self.env[key] = value
                self.check(image_sources={"beszel": "example/lab"})
            self.env[key] = original

    def test_beszel_requires_both_configuration_hashes(self):
        for key in ("HOST_HASHES", "AGENT_HASHES", "LIVE_HASHES"):
            self.select_beszel(hub="0.20.2")
            self.env[key] = self.env[key].replace("b" * 64, "c" * 64)
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(SystemExit, "Compose configuration differs"),
            ):
                self.check(image_sources={"beszel": "example/lab"})
        self.select_beszel(hub="0.20.2")
        for key in ("HOST_HASHES", "AGENT_HASHES", "LIVE_HASHES"):
            self.env[key] = f"beszel {'a' * 64}"
        with self.assertRaisesRegex(SystemExit, "Compose configuration differs"):
            self.check(image_sources={"beszel": "example/lab"})

    def select_miniflux(self, app=None, database=None):
        self.names = ("miniflux",)
        directory = self.root / "miniflux"
        directory.mkdir(exist_ok=True)
        self.mounts = [self.mount("miniflux")]
        base_app = "miniflux/miniflux:2.3.6"
        base_db = "postgres:19.9-alpine"
        rows, changes = [], {}
        for service, current, base in (
            ("miniflux", app, base_app),
            ("db", database, base_db),
            ("db-dump", database, base_db),
        ):
            if current:
                changes[service] = {"image": current}
            paths = f"{directory}/compose.yaml" + (",-" if current else "")
            rows.append(f"{service} {paths} {current or base}")
        hashes = [f"miniflux {'a' * 64}", f"db {'b' * 64}", f"db-dump {'c' * 64}"]
        self.env.update(
            BASE_APP=f"{base_db}\n{base_app}",
            BASE_DB=base_db,
            BASE_DUMP=f"{base_db}\n{base_db}",
            INSPECT="\n".join(reversed(rows)),
            MODEL=json.dumps({"services": changes}, separators=(",", ":"))
            if changes
            else "",
            HOST_HASHES="\n".join(hashes),
            AGENT_HASHES="\n".join(reversed(hashes)),
            LIVE_HASHES="\n".join(hashes),
        )

    def test_miniflux_and_postgres_patch_updates_can_run_independently(self):
        for app in (None, "miniflux/miniflux:2.4.0"):
            for database in (None, "postgres:19.10-alpine"):
                with self.subTest(app=app, database=database):
                    self.select_miniflux(app, database)
                    self.check(image_sources={"miniflux": "example/lab"})
                    self.env["BASE_APP"] = "\n".join(
                        reversed(self.env["BASE_APP"].splitlines())
                    )
                    self.check(image_sources={"miniflux": "example/lab"})

    def test_miniflux_rejects_major_switch_downgrade_and_nonstandard_tags(self):
        for image in (
            "postgres:20.0-alpine",
            "postgres:19.8-alpine",
            "postgres:19.10",
            "postgres:19.10.1-alpine",
            "postgres:019.10-alpine",
            "postgres:19.010-alpine",
            "postgres:19.10-alpine3.22",
            "other/postgres:19.10-alpine",
        ):
            with (
                self.subTest(image=image),
                self.assertRaisesRegex(SystemExit, "stable image"),
            ):
                self.select_miniflux(database=image)
                self.check(image_sources={"miniflux": "example/lab"})
        for image in (
            "miniflux/miniflux:2.3.5",
            "miniflux/miniflux:v2.4.0",
            "miniflux/miniflux:2.4-alpine",
        ):
            with (
                self.subTest(image=image),
                self.assertRaisesRegex(SystemExit, "stable image"),
            ):
                self.select_miniflux(app=image)
                self.check(image_sources={"miniflux": "example/lab"})

    def test_miniflux_requires_matching_database_and_dump_even_without_stdin(self):
        for database in (None, "postgres:19.10-alpine"):
            self.select_miniflux(database=database)
            db, rows = self.env["BASE_DB"], self.env["INSPECT"]
            for key, value in (
                ("BASE_DB", db + "\n" + db),
                ("BASE_APP", "miniflux/miniflux:2.3.6"),
                ("BASE_APP", db + "\n" + self.env["BASE_APP"]),
                ("BASE_DUMP", db),
                ("BASE_DUMP", db + "\npostgres:19.11-alpine"),
                ("INSPECT", rows.replace(database or db, "postgres:19.11-alpine", 1)),
                (
                    "INSPECT",
                    rows.replace("miniflux/miniflux:2.3.6", "miniflux/miniflux:2.4.0"),
                ),
                (
                    "INSPECT",
                    rows.replace(",- ", " ", 1)
                    if database
                    else rows.replace(db, "postgres:19.10-alpine"),
                ),
            ):
                original = self.env[key]
                with (
                    self.subTest(key=key, database=database, value=value),
                    self.assertRaisesRegex(SystemExit, "stable image"),
                ):
                    self.env[key] = value
                    self.check(image_sources={"miniflux": "example/lab"})
                self.env[key] = original

    def test_only_selected_projects_with_exact_binds_are_allowed(self):
        for mounts in (
            self.mounts[1:],
            [self.mount("notify", writable=True), *self.mounts[1:]],
            [*self.mounts[:3], self.mount("backrest/bin")],
            [self.mount("notify") | {"Type": "volume"}, *self.mounts[1:]],
            [self.mount("notify") | {"Source": "/other"}, *self.mounts[1:]],
            [*self.mounts, self.mount("gatus")],
            [*self.mounts, self.mount("notify/config")],
            [*self.mounts, self.mount("notify") | {"Destination": "/alias"}],
            [*self.mounts, self.mount(".")],
        ):
            with (
                self.subTest(mounts=mounts),
                self.assertRaisesRegex(SystemExit, "mounts"),
            ):
                self.check(mounts)

    def test_missing_extra_and_linked_overrides(self):
        for name in (
            "notify/compose.override.yaml",
            "beszel/compose.override.yml",
            "backrest/docker-compose.override.yaml",
        ):
            with self.subTest(name=name), self.assertRaises(SystemExit):
                (self.root / name).touch()
                self.check()
            (self.root / name).unlink()
        path = self.root / "backrest/compose.override.yaml"
        path.unlink()
        with self.assertRaises(SystemExit):
            self.check()
        path.symlink_to(self.root / "beszel/compose.override.yaml")
        with self.assertRaises(SystemExit):
            self.check()

    def test_missing_duplicate_and_different_hashes_are_private(self):
        for key in ("HOST_HASHES", "AGENT_HASHES", "LIVE_HASHES"):
            initial = self.env[key]
            for value in (
                "",
                "db",
                SERVICES.splitlines()[0],
                SERVICES + "\n" + SERVICES,
                SERVICES.replace("a" * 64, "f" * 64),
            ):
                with self.subTest(key=key), self.assertRaises(SystemExit) as caught:
                    self.env[key] = value
                    self.check()
                self.assertIn("notify", str(caught.exception))
                self.assertNotIn("f" * 64, str(caught.exception))
            self.env[key] = initial
