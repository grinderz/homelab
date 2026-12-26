"""Exercise appdata hooks without contacting a Docker daemon."""

import json
import runpy
import subprocess
import unittest
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def load(name):
    spec = spec_from_file_location(
        name, Path(__file__).parents[1] / "scripts" / (name + ".py")
    )
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


configure = load("configure")


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.pgdata = "/var/lib/postgresql/data"

        def bind(source, rw=True):
            return {"Source": source, "RW": rw}

        self.mounts = {
            "backrest": {
                "/seed": bind("/srv/apps/homelab/backrest/config", False),
                "/userdata/appdata": bind("/srv/apps", False),
                "/userdata/appdata/exports": bind("/hdd/dumps", False),
                "/data": bind("/srv/apps/settings"),
                "/cache": bind("/ssd/cache"),
            },
            "miniflux-db": {"/var/lib/postgresql/data": bind("/srv/apps/pg16")},
            "miniflux-db-dump": {"/dumps": bind("/hdd/dumps")},
            "beszel": {"/beszel_data": bind("/srv/apps/hub")},
            "gatus": {
                "/data": bind("/srv/apps/status"),
                "/config": bind("/srv/apps/homelab/gatus/config", False),
            },
            "rtorrent": {
                "/data": bind("/srv/apps/client/data"),
                "/passwd": bind("/srv/apps/client/auth"),
            },
        }

    def test_komodo_sources_follow_rotation_without_including_sibling_files(self):
        dumps = "/userdata/komodo/dumps"
        keys = "/userdata/komodo/agent-keys"
        key = keys + "/periphery.key"
        expected = {"/hdd/exports": dumps, "/ssd/agent-keys": keys}
        reader = self.mounts["backrest"]
        for src, dst in expected.items():
            reader[dst] = {"Source": src, "RW": False, "Type": "bind"}

        completed = dumps + "/2026-01-02_01-00-00/"
        files = "\0".join(completed + f for f in ("COMPLETE", "Server.gz", "Stack.gz"))
        with (
            patch.object(configure, "check_komodo_binds"),
            patch.object(configure, "docker", return_value=files.encode()) as probe,
        ):
            paths = configure.sources(self.mounts, self.pgdata, komodo=expected)
            self.assertEqual(probe.call_args.args[0][-2:], [dumps, key])
        plan = {"id": "appdata", "paths": [str(configure.APPDATA), configure.CONFIG]}
        config = {"plans": [plan]}
        configure.configure(config, paths)
        configure.configure(config, paths)
        self.assertEqual(
            plan["paths"], [str(configure.APPDATA), configure.CONFIG, dumps, key]
        )
        for bad in (
            plan | {"paths": plan["paths"] + [keys]},
            plan | {"paths": plan["paths"] + [keys + "/core.pub"]},
            plan | {"paths": plan["paths"] + ["/userdata/komodo"]},
            plan | {"excludes": ["*.key"]},
            plan | {"excludes": [dumps + "/*/Server.gz"]},
            plan | {"excludes": ["*.gz"]},
            plan | {"excludes": ["**/*.gz"]},
            plan | {"excludes": ["Server.gz"]},
            plan | {"excludes": ["COMPLETE"]},
            plan | {"excludes": ["Stats.gz"]},
        ):
            before = deepcopy(bad)
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                configure.configure({"plans": [bad]}, paths)
            self.assertEqual(bad, before)
        for path in (dumps, keys, key, "/userdata/komodo"):
            other = {"id": "other", "paths": [path]}
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                configure.configure({"plans": [plan, other]}, paths)
        with self.assertRaisesRegex(RuntimeError, "stale Komodo"):
            configure.configure(config, configure.sources(self.mounts, self.pgdata))
        for change in (
            {keys: reader[keys] | {"RW": True}},
            {dumps: reader[dumps] | {"Source": "/other"}},
            {key: reader[keys]},
            {"/userdata/all": reader[keys] | {"Source": "/ssd"}},
            {"/userdata/appdata/manual-keys": reader[keys]},
            {
                "/userdata/appdata/manual-key": reader[keys]
                | {"Source": "/ssd/agent-keys/periphery.key"}
            },
        ):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                configure.komodo_sources(reader | change, expected)
        with self.assertRaises(RuntimeError):
            configure.komodo_sources({}, expected)

    def test_unrelated_custom_komodo_path_survives_without_opt_in(self):
        custom = "/userdata/komodo/project-files"
        self.mounts["backrest"][custom] = {
            "Source": "/srv/project-files",
            "RW": False,
            "Type": "bind",
        }
        paths = configure.sources(self.mounts, self.pgdata, komodo={})
        base = [str(configure.APPDATA), configure.CONFIG]
        for source in (custom, "/userdata/komodo", "/userdata"):
            original = base + [source]
            plan = {"id": "appdata", "paths": original.copy()}
            with self.subTest(source=source):
                configure.configure({"plans": [plan]}, paths)
                self.assertEqual(plan["paths"], original)
        for stale in (
            configure.KOMODO_DUMPS,
            configure.PERIPHERY_KEY,
            configure.AGENT_KEYS,
        ):
            bad = {"id": "appdata", "paths": base + [str(stale)]}
            with (
                self.subTest(stale=stale),
                self.assertRaisesRegex(RuntimeError, "stale Komodo"),
            ):
                configure.configure({"plans": [bad]}, paths)

        self.mounts["backrest"][str(configure.KOMODO_DUMPS)] = {
            "Source": "/disk/dumps",
            "RW": False,
            "Type": "bind",
        }
        paths = configure.sources(self.mounts, self.pgdata, komodo={})
        plan = {"id": "appdata", "paths": base + ["/userdata"]}
        with self.assertRaisesRegex(RuntimeError, "stale Komodo"):
            configure.configure({"plans": [plan]}, paths)

    def test_komodo_probe_checks_the_completed_dump_and_regular_key(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        dumps, key = root / "dumps", root / "periphery.key"
        latest = dumps / "2026-01-02_01-00-00"
        latest.mkdir(parents=True)
        (dumps / "2026-01-03_01-00-00").mkdir()
        expected = {
            "/disk/dumps": str(configure.KOMODO_DUMPS),
            "/ssd/keys": str(configure.AGENT_KEYS),
        }
        reader = {
            dst: {"Type": "bind", "Source": src, "RW": False}
            for src, dst in expected.items()
        }

        def execute(args):
            return subprocess.check_output(
                [*args[2:-2], dumps, key], stderr=subprocess.PIPE
            )

        def rejected(message):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                configure.komodo_sources(reader, expected)
            self.assertIn(message, caught.exception.stderr.decode())

        with (
            patch.object(configure, "check_komodo_binds"),
            patch.object(configure, "docker", execute),
        ):
            rejected("periphery.key")
            key.write_text("test")
            rejected("Backup Core Database")
            marker = latest / "COMPLETE"
            listing = "Server 1\nStack 1\nProcedure 3\nStats 2\nResourceSync 0"
            marker.write_text(listing)
            for file in (
                latest / "Server.gz",
                latest / "Stack.gz",
                latest / "Procedure.gz",
                dumps / "Stats.gz",
            ):
                rejected(file.name)
                file.write_text("test")
            files = configure.komodo_sources(reader, expected)
            self.assertIn(latest / "Server.gz", files)
            self.assertIn(latest / "ResourceSync.gz", files)
            self.assertIn(dumps / "Stats.gz", files)
            self.assertNotIn(latest / "Stats.gz", files)
            (dumps / "Stats.gz").unlink()
            marker.write_text("Server 1\nStats 0\n")
            configure.komodo_sources(reader, expected)
            marker.write_text("Server 1\n")
            configure.komodo_sources(reader, expected)
            (dumps / "Stats.gz").write_text("test")
            paths = configure.sources(self.mounts, self.pgdata)
            paths["komodo"] = files
            plan = {
                "id": "appdata",
                "paths": [str(configure.APPDATA)],
                "excludes": ["ResourceSync.gz"],
            }
            with self.assertRaisesRegex(RuntimeError, "ResourceSync"):
                configure.configure({"plans": [plan]}, paths)

            for bad in (
                "Stack 1",
                "Server 0",
                "Server 1\nServer 2",
                "Server 1\nStack",
                "Server 1\nStack -1",
                "Server 1\n../Stats 1",
                "Server 1\nStack 1 extra",
            ):
                with self.subTest(marker=bad):
                    marker.write_text(bad)
                    rejected("COMPLETE")
            marker.write_text(listing + "\n")
            for file in (key, marker, latest / "Stack.gz", dumps / "Stats.gz"):
                with self.subTest(file=file):
                    contents = file.read_text()
                    file.write_text("")
                    rejected(file.name)
                    file.unlink()
                    file.symlink_to(latest / "Server.gz")
                    rejected(file.name)
                    file.unlink()
                    file.write_text(contents)
            (dumps / "2026-01-04_01-00-00").symlink_to(latest)
            rejected("symlinked Komodo dump")

    def test_komodo_must_match_the_active_containers(self):
        def bind(source):
            return {"Source": source, "Type": "bind"}

        mounts = {
            "core": {
                "/backups": bind("/disk/dumps"),
                "/agent-keys": bind("/ssd/agent-keys"),
                "/config/keys": bind("/ssd/core-keys"),
            },
            "periphery": {"/config/keys": bind("/ssd/agent-keys")},
            "mongo": {
                "/data/db": bind("/ssd/mongo"),
                "/data/db/journal": bind("/fast/journal"),
                "/data/configdb": bind("/other/mongo-config"),
            },
        }
        reader = {
            str(configure.KOMODO_DUMPS): {"Source": "/disk/dumps", "RW": False},
            str(configure.AGENT_KEYS): {"Source": "/ssd/agent-keys", "RW": False},
        }
        with (
            patch.object(
                configure,
                "docker",
                side_effect=lambda args, **kw: args[4].split("=")[-1],
            ),
            patch.object(
                configure, "read_mounts", side_effect=lambda n: {n: mounts[n]}
            ),
        ):
            configure.check_komodo_binds(reader)
            for source in (
                "/ssd/core-keys",
                "/ssd/core-keys/core.key",
                "/ssd/mongo",
                "/fast/journal",
                "/other/mongo-config",
                "/other",
            ):
                extra = {"/userdata/appdata/manual": bind(source) | {"RW": False}}
                with (
                    self.subTest(source=source),
                    self.assertRaisesRegex(RuntimeError, "Backrest exposes Komodo"),
                ):
                    configure.check_komodo_binds(reader | extra)
            with patch.dict(mounts["mongo"], {"/data/db": {"Type": "volume"}}):
                with self.assertRaisesRegex(RuntimeError, "mongo bind"):
                    configure.check_komodo_binds(reader)
            with patch.dict(mounts["core"], {"/agent-keys": bind("/old/keys")}):
                with self.assertRaisesRegex(RuntimeError, "core"):
                    configure.check_komodo_binds(reader)
            mounts["periphery"]["/config/keys"]["Source"] = "/old/agent-keys"
            with self.assertRaisesRegex(RuntimeError, "periphery"):
                configure.check_komodo_binds(reader)

    def test_live_config_must_actually_require_login(self):
        configured = {"users": [{"name": "admin"}]}
        configure.check_admin({"auth": configured})
        for bad in (
            {},
            {"disabled": True},
            configured | {"disabled": True},
            {"users": [{"name": "other"}]},
        ):
            with self.subTest(auth=bad), self.assertRaisesRegex(RuntimeError, "admin"):
                configure.check_admin({"auth": bad})

    def test_configure_refuses_live_anonymous_access_before_plan_changes(self):
        for entry, sources in (("admin/entry", ()), ("", configure.KOMODO_PATHS)):
            with (
                self.subTest(entry=entry),
                patch.dict(
                    configure.os.environ,
                    {
                        "DEPLOY_PATH": "/srv/lab",
                        "BACKREST_ADMIN_ENTRY": entry,
                        "KOMODO_BACKUP_MOUNTS": "{}",
                    },
                    clear=True,
                ),
                patch.object(configure.sys, "argv", ["configure.py", "stub"]),
                patch.object(configure, "check_quiesce"),
                patch.object(configure, "docker", return_value=self.pgdata),
                patch.object(configure, "read_mounts", return_value=self.mounts),
                patch.object(configure, "sources", return_value={"komodo": sources}),
                patch.object(
                    configure, "api", return_value={"auth": {"disabled": True}}
                ) as api,
                patch.object(configure, "configure") as apply,
            ):
                with self.assertRaisesRegex(RuntimeError, "admin login"):
                    configure.main()
                api.assert_called_once_with("GetConfig", {})
                apply.assert_not_called()

    def test_api_sends_auth_and_config_only_in_stdin(self):
        body = {"hooks": ['echo "a"\n', "sensitive-value"]}
        header = "Authorization: Basic example-record"
        with (
            patch.object(configure, "curl_header", return_value=header + "\n"),
            patch.object(configure, "docker", return_value="{}") as run,
        ):
            configure.api("SetConfig", body)
        argv = run.call_args.args[0]
        self.assertNotIn(header, str(argv))
        self.assertNotIn("sensitive-value", str(argv))
        self.assertIn("-i", argv)
        self.assertIn("--config", argv)
        request = dict(
            line.split(" = ", 1) for line in run.call_args.kwargs["input"].splitlines()
        )
        self.assertEqual(json.loads(request["header"]), header)
        self.assertEqual(json.loads(json.loads(request["data-binary"])), body)

    def test_custom_layout_and_nested_dump_bind(self):
        paths = configure.sources(self.mounts, self.pgdata)
        self.assertEqual(str(paths["db"]), "/userdata/appdata/pg16")
        self.assertEqual(str(paths["dumps"]), "/userdata/appdata/exports")
        self.assertEqual(str(paths["passwd"]), "/userdata/appdata/client/auth")
        self.assertNotIn(configure.APPDATA / "cache", paths["private"])
        self.mounts["miniflux-db"]["/var/lib/postgresql/data"]["Source"] = "/srv/other"
        with self.assertRaises(RuntimeError):
            configure.sources(self.mounts, self.pgdata)

    def test_service_and_checkout_use_the_most_specific_read_only_bind(self):
        mounts = self.mounts["backrest"]
        mounts["/userdata/appdata/deployed"] = {
            "Source": "/srv/apps/homelab",
            "RW": False,
        }
        mounts["/userdata/appdata/writable"] = {
            "Source": "/srv/apps/homelab/gatus",
            "RW": True,
        }
        paths = configure.sources(self.mounts, self.pgdata)
        checkout = configure.APPDATA / "deployed"
        self.assertEqual(paths["config"], checkout / "gatus/config")
        self.assertIn(checkout / "gatus/compose.yaml", paths["deployment"])

    def test_checkout_matches_the_selected_host_path_before_probing_files(self):
        mounts = self.mounts["backrest"]
        mounts["/seed"]["Source"] = "/srv/apps/other/backrest/config"
        mounts["/opt/quiesce"] = {"Source": "/srv/apps/other/backrest/bin", "RW": False}
        with self.assertRaisesRegex(RuntimeError, "DEPLOY_PATH"):
            configure.sources(
                self.mounts,
                self.pgdata,
                deploy_path="/srv/apps/homelab",
                check_files=lambda *_: self.fail("Probed the wrong deployment"),
            )
        for path in ("/srv/apps/other", "//srv/apps/other/"):
            configure.sources(self.mounts, self.pgdata, deploy_path=path)

    def test_old_seed_cannot_follow_gatus_to_a_new_deployment(self):
        mounts = self.mounts["backrest"]
        mounts["/seed"] = {"Source": "/srv/apps/old/backrest/config", "RW": False}
        for client in ("/srv/apps/shared/bin", "/srv/apps/homelab/backrest/bin"):
            mounts["/opt/quiesce"] = {"Source": client, "RW": False}
            with (
                self.subTest(client=client),
                self.assertRaisesRegex(RuntimeError, "DEPLOY_PATH"),
            ):
                configure.sources(
                    self.mounts, self.pgdata, deploy_path="/srv/apps/homelab"
                )

    @patch.object(configure, "docker")
    def test_custom_backrest_binds_require_the_compose_working_directory(self, docker):
        mounts = self.mounts["backrest"]
        mounts["/seed"]["Source"] = "/srv/apps/shared/config"
        mounts["/opt/quiesce"] = {"Source": "/srv/apps/shared/bin", "RW": False}
        deploy = "/srv/apps/homelab"
        docker.return_value = deploy + "/backrest\n"
        configure.sources(self.mounts, self.pgdata, deploy_path=deploy)
        docker.assert_called_once_with(
            [
                "inspect",
                "-f",
                '{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
                "backrest",
            ],
            text=True,
        )
        for label in (
            "",
            "<no value>",
            "relative/backrest",
            deploy + "/../backrest",
            deploy + "/gatus",
            "/srv/apps/old/backrest",
        ):
            docker.return_value = label + "\n"
            with (
                self.subTest(label=label),
                self.assertRaisesRegex(RuntimeError, "DEPLOY_PATH"),
            ):
                configure.sources(
                    self.mounts,
                    self.pgdata,
                    deploy_path=deploy,
                    check_files=lambda *_: self.fail("Probed an unverified checkout"),
                )

    def test_postgres_wal_must_be_visible_in_the_reader(self):
        wal = self.pgdata + "/pg_wal"
        mounts = self.mounts["miniflux-db"]
        for kind in ("bind", "volume", "tmpfs"):
            mounts[wal] = {"Source": "/disk/wal", "RW": True, "Type": kind}
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(RuntimeError, "pg_wal"),
            ):
                configure.sources(self.mounts, self.pgdata)

        mounts[wal]["Type"] = "bind"
        self.mounts["backrest"]["/userdata/appdata/pg16/pg_wal"] = {
            "Source": "/disk/wal",
            "RW": False,
        }
        configure.sources(self.mounts, self.pgdata)

    def test_nested_reader_mount_cannot_replace_backup_data(self):
        for target in ("pg16/base", "hub", "client", "exports/hidden"):
            mounts = deepcopy(self.mounts)
            mounts["backrest"][f"/userdata/appdata/{target}"] = {
                "Source": "/srv/old",
                "RW": False,
            }
            with (
                self.subTest(target=target),
                self.assertRaisesRegex(RuntimeError, "hides"),
            ):
                configure.sources(mounts, self.pgdata)

        # A redundant read-only bind of the original directory still exposes it.
        self.mounts["backrest"]["/userdata/appdata/pg16/base"] = {
            "Source": "/srv/apps/pg16/base",
            "RW": False,
        }
        configure.sources(self.mounts, self.pgdata)

    @patch.object(configure, "docker")
    def test_volume_hiding_a_database_directory_survives_inspect(self, docker):
        self.mounts["backrest"]["/userdata/appdata/pg16/base"] = {
            "Type": "volume",
            "Source": "/volumes/data",
            "RW": False,
        }
        docker.return_value = "\n".join(
            f"/{name} "
            + json.dumps(
                [
                    {"Type": "bind", "Destination": dest, **info}
                    for dest, info in mounts.items()
                ]
            )
            for name, mounts in self.mounts.items()
        )
        with self.assertRaisesRegex(RuntimeError, "hides"):
            configure.sources(configure.read_mounts(*self.mounts), self.pgdata)

    def test_flag_comments_match_backrest(self):
        flags = [
            "# --exclude pg16",
            "--exclude # disabled suffix",
            "pg16",
            "--verbose # --exclude pg16\n--exclude 'name#1'",
            r"--exclude=name#2 --exclude 'a # b' --exclude \#literal",
        ]
        self.assertEqual(
            list(configure.flag_exclusions(flags)),
            [(p, False) for p in ("pg16", "name#1", "name#2", "a # b", "#literal")],
        )

    def test_other_plans_and_repositories_must_declare_sources_in_paths(self):
        paths = configure.sources(self.mounts, self.pgdata)
        appdata = {"id": "appdata", "repo": "local", "paths": [str(configure.APPDATA)]}
        flash = {"id": "flash", "repo": "usb", "paths": ["/userdata/boot/config"]}
        repo = {"id": "usb"}
        config = {"plans": [appdata, flash], "repos": [{"id": "local"}, repo]}
        for owner, field in ((flash, "backup_flags"), (repo, "flags")):
            for flags in (
                [str(paths["db"])],
                ["--tag 'weekly backup'", f"'{paths['dumps']}'"],
                ["-- /userdata"],
                ["--files-from=/userdata/boot/list"],
                ["-v --files-from-raw", "/userdata/boot/list"],
                ["--exclude '*.tmp' # comment\n--files-from-verbatim=list"],
                ["--stdin"],
                ["--stdin-from-command=true"],
                ["--tag --exclude", str(paths["db"])],
                ["--hostname --tag", str(paths["db"])],
            ):
                owner[field] = flags
                before = deepcopy(config)
                with self.subTest(field=field, flags=flags):
                    with self.assertRaisesRegex(RuntimeError, "flash.*paths"):
                        configure.configure(config, paths)
                    self.assertEqual(config, before)
            del owner[field]

        # A separate filesystem boundary or an exclusion on flash cannot
        # hide a required file in the independent appdata snapshot.
        flash["backup_flags"] = [
            "--one-file-system",
            "-vxe '*.tmp'",
            "--exclude-file",
            "/userdata/boot/patterns",
            "--exclude-if-present .ignore --exclude-larger-than 1G",
            "--tag '--files-from=label' # --files-from=list",
            "--stdin=false --stdin-from-command=0 --stdin-filename exported",
        ]
        repo["flags"] = ["--limit-upload", "128"]
        before = deepcopy(config)
        configure.configure(config, paths)
        self.assertEqual(flash, before["plans"][1])
        self.assertEqual(config["repos"], before["repos"])

    def test_case_insensitive_exclusions_and_restic_flags(self):
        paths = configure.sources(self.mounts, self.pgdata)
        plan = {"id": "appdata", "repo": "local", "paths": [str(configure.APPDATA)]}
        repo = {"id": "local"}
        config = {"plans": [plan], "repos": [repo]}
        for obj, key, flags in [
            (plan, "iexcludes", ["/USERDATA/APPDATA/PG16"]),
            (plan, "iexcludes", ["PG_XACT/*"]),
            (plan, "iexcludes", ["*.DUMP"]),
            (plan, "backup_flags", ["--exclude=/userdata/appdata/pg16"]),
            (plan, "backup_flags", ["--verbose --iexclude 'PG_WAL/*'"]),
            (plan, "backup_flags", ["-e", "base/*"]),
            (plan, "backup_flags", ["-epg16"]),
            (plan, "backup_flags", ["-vepg16"]),
            (plan, "backup_flags", ["-ve", "pg16"]),
            (plan, "backup_flags", ["-qfe=pg16"]),
            (plan, "backup_flags", ["-vx"]),
            (plan, "backup_flags", ["-xf"]),
            (plan, "backup_flags", ["-xf=false"]),
            (repo, "flags", ['--exclude "global/*"']),
            (repo, "flags", ["--iexclude=CONFIG.JSON"]),
            (plan, "backup_flags", ["--exclude-file=/tmp/patterns"]),
            (plan, "backup_flags", ["--iexclude-file /tmp/patterns"]),
            (plan, "backup_flags", ["--exclude-if-present PG_VERSION"]),
            (plan, "backup_flags", ["--exclude-larger-than 1"]),
            (plan, "backup_flags", ["--one-file-system"]),
            (plan, "backup_flags", ["-x"]),
            (plan, "backup_flags", ["--exclude # reason", "pg16"]),
            (plan, "backup_flags", ["--tag -e --exclude=.env"]),
            (repo, "flags", [r'"--exclu\de" .env']),
            (repo, "flags", [r'"--dry\-run"']),
            (plan, "backup_flags", ["--exclude --dry-run"]),
            (plan, "backup_flags", ["--http-user-agent --tag --exclude=.env"]),
            (plan, "backup_flags", ["--files-from list"]),
            (plan, "backup_flags", ["--files-from-raw=list"]),
            (repo, "flags", ["--files-from-verbatim list"]),
            (plan, "backup_flags", ["--stdin=true"]),
            (repo, "flags", ["--stdin-from-command"]),
            (plan, "backup_flags", ["-- /data"]),
            (plan, "backup_flags", ["/repos/local"]),
        ]:
            obj[key] = flags
            candidate = deepcopy(config)
            with self.subTest(key=key, flags=flags):
                with self.assertRaisesRegex(RuntimeError, "hides|Review appdata"):
                    configure.configure(candidate, paths)
                self.assertEqual(candidate, config)
            del obj[key]

        config["repos"].append({"id": "other", "flags": ["--exclude pg16"]})
        lock = paths["data"] / "rtorrent/.session/rtorrent.lock"
        plan["iexcludes"] = ["*.bak", str(lock).upper()]
        plan["backup_flags"] = [
            "--exclude PG16",
            "--iexclude='*.TMP'",
            "--verbose",
            "-vfe=*.bak",
            "-vx=false",
            "-Hexample",
            "--tag -nightly",
            "--exclude=-old",
            "--one-file-system=false",
        ]
        repo["flags"] = ["--limit-upload 123", "# --exclude pg16"]
        before = deepcopy(config)
        configure.configure(config, paths)
        self.assertEqual(config["repos"], before["repos"])
        for key in ("iexcludes", "backup_flags"):
            self.assertEqual(plan[key], before["plans"][0][key])

    def test_persistent_dry_run_cannot_report_success_without_a_snapshot(self):
        paths = configure.sources(self.mounts, self.pgdata)
        plan = {"id": "appdata", "repo": "local", "paths": [str(configure.APPDATA)]}
        repo = {"id": "local"}
        config = {"plans": [plan], "repos": [repo]}
        for obj, key in [(plan, "backup_flags"), (repo, "flags")]:
            for flag in (
                "--dry-run",
                "--verbose --dry-run=true",
                "-n",
                "-vn",
                "-nv",
                "-qfn=1",
                "-nf=false",
                "--tag -e --dry-run",
                "-H -e -n",
                "--http-user-agent --tag --dry-run",
            ):
                obj[key] = [flag]
                before = deepcopy(config)
                with self.subTest(key=key, flag=flag):
                    with self.assertRaisesRegex(RuntimeError, "--dry-run"):
                        configure.configure(config, paths)
                    self.assertEqual(config, before)
            del obj[key]

        for flag in ("--help", "-h", "-vh"):
            plan["backup_flags"] = [flag]
            with (
                self.subTest(flag=flag),
                self.assertRaisesRegex(RuntimeError, "--help"),
            ):
                configure.configure(config, paths)

        config["repos"].append({"id": "other", "flags": ["-n"]})
        plan["backup_flags"] = [
            "--dry-run=false",
            "-n=0",
            "-vn=F",
            "-Hnightly",
            "-enotes",
            "# --dry-run",
        ]
        repo["flags"] = ["--limit-upload 123"]
        before = deepcopy(config)
        configure.configure(config, paths)
        self.assertEqual(plan["backup_flags"], before["plans"][0]["backup_flags"])
        self.assertEqual(config["repos"], before["repos"])

    def test_exclusions_preserve_settings_and_scripts_in_relocated_checkout(self):
        self.mounts["gatus"]["/config"]["Source"] = "/opt/stacks/gatus/config"
        self.mounts["backrest"]["/seed"]["Source"] = "/opt/stacks/backrest/config"
        self.mounts["backrest"]["/userdata/appdata/deployed"] = {
            "Source": "/opt/stacks",
            "RW": False,
        }
        paths = configure.sources(self.mounts, self.pgdata)
        plan = {"id": "appdata", "repo": "local", "paths": [str(configure.APPDATA)]}
        repo = {"id": "local"}
        config = {"plans": [plan], "repos": [repo]}
        for obj, key, pattern in [
            (plan, "excludes", ".env"),
            (plan, "excludes", "rclone.conf"),
            (plan, "excludes", "compose.yaml"),
            (plan, "excludes", "/userdata/appdata/deployed/miniflux"),
            (plan, "excludes", "deployed/notify"),
            (plan, "excludes", "deployed/beszel/.env"),
            (plan, "excludes", "deployed/rtorrent/config/*"),
            (plan, "iexcludes", "**/NOTIFY/config/*.YML"),
            (plan, "backup_flags", "-ve**/cloud-sync/scripts/loop.sh"),
            (repo, "flags", "--iexclude DEPLOYED/BACKREST/quiesce.yaml"),
        ]:
            obj[key] = [pattern]
            before = deepcopy(config)
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(RuntimeError, "hides.*deployed/"):
                    configure.configure(config, paths)
                self.assertEqual(config, before)
            del obj[key]
        plan["excludes"] = ["*.example", "deployed/*/tests", "other/notify"]
        configure.configure(config, paths)

    @patch.object(configure, "docker")
    def test_check_deployed_overrides_and_config_files(self, docker):
        plan = {"id": "appdata", "paths": [str(configure.APPDATA)]}
        config = {"plans": [plan]}
        with TemporaryDirectory() as directory:
            checkout = Path(directory).resolve()
            mandatory = checkout / "required"
            mandatory.write_text("test")

            def probe(args):
                self.assertEqual(args[:2], ["exec", "backrest"])
                self.assertEqual(args[-1], "/userdata/appdata/homelab")
                return subprocess.check_output(
                    [*args[2:-4], mandatory, mandatory, mandatory, checkout],
                    stderr=subprocess.PIPE,
                )

            docker.side_effect = probe

            def sources():
                return configure.sources(
                    self.mounts, self.pgdata, check_files=configure.check_deployed_files
                )

            plan["excludes"] = ["compose.override.yaml", "*.filter"]
            configure.configure(config, sources())
            for name in (
                "backrest/compose.override.yaml",
                "cloud-sync/config/custom remote.filter",
                "notify/config/alerts.yml",
                "gatus/config/checks.yaml",
                "backrest/config/archive.json",
            ):
                file = checkout / name
                file.parent.mkdir(parents=True)
                file.write_text("no contents in the inventory")
                plan["excludes"] = [name]
                with (
                    self.subTest(name=name),
                    self.assertRaisesRegex(RuntimeError, "hides"),
                ):
                    configure.configure(config, sources())
            (checkout / "pg_tblspc").mkdir()
            for name in ("base", "global", "pg_xact", "pg_wal", "pg_tblspc/16384"):
                link = checkout / name
                link.symlink_to(checkout / "external")
                with (
                    self.subTest(name=name),
                    self.assertRaises(subprocess.CalledProcessError),
                ):
                    sources()
                link.unlink()
            mandatory.unlink()
            with self.assertRaises(subprocess.CalledProcessError):
                sources()

    @patch.object(configure, "docker")
    def test_physical_cluster_must_be_reachable_without_following_symlinks(
        self, docker
    ):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        cluster = root / "19/docker"
        cluster.mkdir(parents=True)
        (cluster / "PG_VERSION").write_text("19")
        (root / "rutorrent.htpasswd").write_text("test")

        def probe(args):
            return subprocess.check_output(
                [*args[2:-4], root / "rutorrent.htpasswd", *args[-3:]],
                stderr=subprocess.PIPE,
            )

        docker.side_effect = probe
        paths = {"db": cluster, "passwd": root}
        configure.check_deployed_files(paths, root)
        for component in (cluster / "PG_VERSION", cluster, cluster.parent):
            moved = component.rename(root / "actual")
            component.symlink_to(moved)
            with (
                self.subTest(component=component),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                configure.check_deployed_files(paths, root)
            component.unlink()
            moved.rename(component)

    def test_gatus_config_alone_cannot_stand_in_for_the_deployment(self):
        self.mounts["backrest"]["/seed"]["Source"] = "/opt/checkout/backrest/config"
        self.mounts["backrest"]["/userdata/appdata/checks"] = {
            "Source": "/opt/checkout/gatus/config",
            "RW": False,
        }
        self.mounts["gatus"]["/config"]["Source"] = "/opt/checkout/gatus/config"
        with self.assertRaisesRegex(RuntimeError, "deployed checkout"):
            configure.sources(self.mounts, self.pgdata)

        self.mounts["backrest"]["/userdata/appdata/deployed"] = {
            "Source": "/opt/checkout",
            "RW": False,
        }
        configure.sources(self.mounts, self.pgdata)
        self.mounts["backrest"]["/userdata/appdata/deployed/notify"] = {
            "Source": "/tmp/unrelated",
            "RW": False,
        }
        with self.assertRaisesRegex(RuntimeError, "hides deployed.*notify"):
            configure.sources(self.mounts, self.pgdata)

    def test_custom_gatus_bind_and_client_bind_protect_both_trees(self):
        self.mounts["backrest"]["/seed"]["Source"] = "/srv/apps/shared/config"
        self.mounts["backrest"]["/opt/quiesce"] = {
            "Source": "/srv/apps/checkout/backrest/bin",
            "RW": False,
        }
        self.mounts["gatus"]["/config"]["Source"] = "/srv/apps/checks"
        paths = configure.sources(self.mounts, self.pgdata)
        # The original Gatus settings directory is no longer in use.
        plan = {
            "id": "appdata",
            "paths": [str(configure.APPDATA)],
            "excludes": ["checkout/gatus/config"],
        }
        configure.configure({"plans": [plan]}, paths)
        for rule in ("checks/config.yaml", "checkout/notify"):
            plan = {
                "id": "appdata",
                "paths": [str(configure.APPDATA)],
                "excludes": [rule],
            }
            with self.subTest(rule=rule), self.assertRaisesRegex(RuntimeError, "hides"):
                configure.configure({"plans": [plan]}, paths)

    def test_postgres_versioned_cluster(self):
        self.mounts["miniflux-db"] = {
            "/var/lib/postgresql": {"Source": "/srv/apps/pg", "RW": True},
        }
        # A mount beside the active cluster cannot mask its contents.
        self.mounts["backrest"]["/userdata/appdata/pg/18"] = {
            "Source": "/archive/pg18",
            "RW": False,
        }
        paths = configure.sources(self.mounts, "/var/lib/postgresql/19/docker")
        self.assertEqual(str(paths["db"]), "/userdata/appdata/pg/19/docker")
        for invalid in (
            "",
            "19/docker",
            "/var/lib/postgresql/../other",
            "/var/lib/postgresql-other",
        ):
            with (
                self.subTest(pgdata=invalid),
                self.assertRaisesRegex(RuntimeError, "PGDATA"),
            ):
                configure.sources(self.mounts, invalid)

    def test_gatus_history_outside_appdata(self):
        self.mounts["gatus"]["/data"]["Source"] = "/ssd/gatus"
        paths = configure.sources(self.mounts, self.pgdata)
        self.assertNotIn("gatus", paths["private"].values())
        plan = {"id": "appdata", "paths": [str(configure.APPDATA)]}
        configure.configure({"plans": [plan]}, paths)
        self.assertFalse(any("gatus" in path for path in plan["excludes"]))

    def test_exclude_every_alias_of_runtime_data(self):
        mounts = self.mounts["backrest"]
        for alias, source in (
            ("/userdata/appdata/aux", "/srv/apps/settings"),
            ("/extra/status", "/srv/apps/status"),
            ("/extra/cache", "/ssd/cache"),
        ):
            mounts[alias] = {"Source": source, "RW": False}
        plan = {"id": "appdata", "paths": ["/userdata/appdata/", "/extra"]}
        config = {"plans": [plan]}
        paths = configure.sources(self.mounts, self.pgdata)
        configure.configure(config, paths)
        for path in (
            "/userdata/appdata/aux",
            "/userdata/appdata/settings",
            "/userdata/appdata/status",
            "/extra/status",
            "/extra/cache",
        ):
            self.assertIn(path, plan["excludes"])
        self.assertNotIn("/data", plan["excludes"])
        before = deepcopy(config)
        configure.configure(config, paths)
        self.assertEqual(config, before)

    def test_generated_exclusions_cannot_be_globs(self):
        for key, name in (
            ("private", "gatus[1]"),
            ("private", "gatus*"),
            ("dumps", "dump?"),
            ("data", r"torrent\data"),
        ):
            with self.subTest(key=key, name=name):
                paths = configure.sources(self.mounts, self.pgdata)
                path = configure.APPDATA / name
                paths[key] = {path: "gatus"} if key == "private" else path
                plan = {"id": "appdata", "paths": [str(configure.APPDATA)]}
                before = deepcopy(plan)
                with self.assertRaisesRegex(RuntimeError, "Glob character"):
                    configure.configure({"plans": [plan]}, paths)
                self.assertEqual(plan, before)

    def test_gatus_history_cannot_hide_backup_sources(self):
        for directory in ("homelab", "homelab/gatus/config", "pg16", "client"):
            with self.subTest(directory=directory):
                self.mounts["gatus"]["/data"]["Source"] = "/srv/apps/" + directory
                with self.assertRaisesRegex(RuntimeError, "separate data directory"):
                    configure.sources(self.mounts, self.pgdata)

    def test_existing_plan_cannot_hide_a_relocated_cluster(self):
        plan = {"id": "appdata", "paths": [str(configure.APPDATA)]}
        config = {"plans": [plan]}
        configure.configure(config, configure.sources(self.mounts, self.pgdata))
        self.mounts["gatus"]["/data"]["Source"] = "/srv/apps/new-history"
        self.mounts["miniflux-db"][self.pgdata]["Source"] = "/srv/apps/status"
        before = deepcopy(config)
        with self.assertRaisesRegex(RuntimeError, "exclusion.*status"):
            configure.configure(config, configure.sources(self.mounts, self.pgdata))
        self.assertEqual(config, before)

    def test_active_plan_exclusions_are_checked_as_path_components(self):
        paths = configure.sources(self.mounts, self.pgdata)
        plan = {"id": "appdata", "paths": [str(configure.APPDATA)]}
        config = {"plans": [plan]}
        configure.configure(config, paths)
        for rule in [
            "/userdata/appdata/pg16",
            "pg16/",
            "appdata/p?16",
            "**/pg[0-9]*",
            "/userdata/**/client",
            "client/**/auth",
            "pg16/*",
            "*.dump",
            "rtorrent",
            "*/.session",
            "config.yaml",
            "/data/config.json",
            "/userdata/appdata/pg16/base/*",
            "pg16/pg_wal/*",
            "pg_wal/*",
            "pg_xact/*",
            "pg_multixact/members/*",
            "pg_twophase/*",
            "pg_hba.conf",
            "postgresql*.conf",
            "base/1234/567",
            "global/*",
            "pg16/base/1234/567",
            "**/.session/*",
            "*.torrent",
            "auxiliary.db*",
            "pg16/global/*",
        ]:
            plan["excludes"] = [rule]
            with self.subTest(rule=rule):
                with self.assertRaisesRegex(RuntimeError, "hides"):
                    configure.configure(config, paths)
                self.assertEqual(plan["excludes"], [rule])
        safe = ["/pg16", "pg160", "/userdata/other/*", "client/*/tmp", "*.tmp"]
        plan["excludes"] = list(safe)
        configure.configure(config, paths)
        self.assertEqual(plan["excludes"][: len(safe)], safe)

    def test_backrest_state_and_cache_cannot_hide_rtorrent(self):
        for mount in ["/data", "/cache"]:
            mounts = deepcopy(self.mounts)
            mounts["backrest"][mount]["Source"] = "/srv/apps/client"
            with (
                self.subTest(mount=mount),
                self.assertRaisesRegex(RuntimeError, "separate"),
            ):
                configure.sources(mounts, self.pgdata)

    def test_deploy_is_required_even_with_external_history(self):
        self.mounts["gatus"]["/data"]["Source"] = "/ssd/gatus"
        self.mounts["gatus"]["/config"]["Source"] = "/opt/homelab/gatus/config"
        with self.assertRaisesRegex(RuntimeError, "gatus:/config"):
            configure.sources(self.mounts, self.pgdata)

    def test_reject_bulk_torrents_under_any_appdata_bind(self):
        config = {"plans": [{"id": "appdata", "paths": [str(configure.APPDATA)]}]}
        for target, source in [
            ("/downloads", "/srv/apps/downloads"),
            ("/incoming", "/srv/apps"),
            ("/music-lib", "/hdd/dumps/music"),
            ("/games", "/hdd"),
        ]:
            self.mounts["rtorrent"][target] = {"Source": source, "RW": True}
            with (
                self.subTest(target=target),
                self.assertRaisesRegex(RuntimeError, "rtorrent:"),
            ):
                configure.configure(config, configure.sources(self.mounts, self.pgdata))
            self.mounts["rtorrent"][target]["Source"] = "/srv/apps-other/bulk"
        configure.configure(config, configure.sources(self.mounts, self.pgdata))

    def test_repository_must_stay_outside_every_snapshot_source(self):
        mounts = self.mounts["backrest"]
        mounts["/repos/local"] = {"Source": "/storage/repo", "RW": True}
        mounts["/userdata/extra"] = {"Source": "/storage", "RW": False}
        plan = {"id": "appdata", "paths": [str(configure.APPDATA)]}
        config = {"plans": [plan]}
        configure.configure(config, configure.sources(self.mounts, self.pgdata))
        for directory, extra in [
            ("/srv/apps/restic", []),
            ("/hdd/dumps/repo", []),
            ("/storage/repo", ["/repos/local"]),
            ("/storage/repo", ["/userdata/extra/repo/data"]),
        ]:
            mounts["/repos/local"]["Source"] = directory
            plan["paths"] = [str(configure.APPDATA), *extra]
            before = deepcopy(config)
            with self.subTest(directory=directory, extra=extra):
                with self.assertRaisesRegex(RuntimeError, "REPO_DIR"):
                    configure.configure(
                        config, configure.sources(self.mounts, self.pgdata)
                    )
                self.assertEqual(config, before)

    def test_extra_sources_cannot_expose_private_runtime_data(self):
        paths = configure.sources(self.mounts, self.pgdata)
        for extra in (
            "/data",
            "/cache",
            "/var/lib",
            "/var/lib/backup-hooks",
            "/run/quiesce",
            "//data/secret",
        ):
            plan = {"id": "appdata", "paths": [str(configure.APPDATA), extra]}
            with (
                self.subTest(path=extra),
                self.assertRaisesRegex(RuntimeError, "sources|paths"),
            ):
                configure.configure({"plans": [plan]}, paths)

    @patch.object(configure, "read_mounts")
    def test_cloud_mounts_must_match_on_first_setup_and_later(self, read_mounts):
        def bind(source, rw=False):
            return {"Type": "bind", "RW": rw, "Source": source}

        plan = {
            "id": "cloud",
            "repo": "local",
            "paths": ["/userdata/cloud", "/userdata/cloud-history"],
        }
        seed = {"plans": [plan]}
        config = {"plans": [], "repos": [{"id": "local"}]}
        mounts = {
            "backrest": {
                "/userdata/cloud": bind("/mirror"),
                "/userdata/cloud-history": bind("/history"),
                "/repos/local": bind("/repo", True),
            },
            "cloud-sync": {
                "/data": bind("/mirror", True),
                "/history": bind("/history", True),
            },
        }
        read_mounts.return_value = mounts
        for owner, field in ((plan, "backup_flags"), (config["repos"][0], "flags")):
            owner[field] = ["--files-from=list"]
            with self.assertRaisesRegex(RuntimeError, "cloud.*paths"):
                configure.add_cloud(config, seed)
            self.assertEqual(config["plans"], [])
            del owner[field]
        configure.add_cloud(config, seed)
        self.assertEqual(config["plans"], [plan])
        config = deepcopy(config)
        config["plans"][0]["schedule"] = "custom"
        config["plans"][0]["paths"][0] += "/"
        active = deepcopy(config)
        configure.add_cloud(config, seed)
        self.assertEqual(config, active)
        for extra in ("/repos/local", "/extras/copy"):
            read_mounts.return_value = deepcopy(mounts)
            read_mounts.return_value["backrest"]["/extras/copy"] = bind("/repo")
            candidate = deepcopy(active)
            candidate["plans"][0]["paths"].append(extra)
            with (
                self.subTest(extra=extra),
                self.assertRaisesRegex(RuntimeError, "REPO_DIR"),
            ):
                configure.add_cloud(candidate, seed)
        for change in (
            {"/userdata/cloud": {}},
            {"/userdata/appdata": bind("/mirror/db")},
            {"/userdata/cloud": bind("/old")},
            {"/userdata/cloud/drive": bind("/repo")},
            {"/userdata/cloud-history/drive": {"Type": "volume"}},
            {"/userdata/cloud-history": bind("/history", True)},
            {"/repos/local": bind("/mirror/restic", True)},
        ):
            read_mounts.return_value = deepcopy(mounts)
            read_mounts.return_value["backrest"].update(change)
            for plans in ([], active["plans"]):
                config = {**active, "plans": plans}
                before = deepcopy(config)
                with (
                    self.subTest(change=change, existing=bool(plans)),
                    self.assertRaises(RuntimeError),
                ):
                    configure.add_cloud(config, seed)
                self.assertEqual(config, before)
        read_mounts.return_value = deepcopy(mounts)
        read_mounts.return_value["backrest"]["/userdata/cloud/drive"] = bind("/extra")
        read_mounts.return_value["cloud-sync"]["/data/drive"] = bind("/extra", True)
        configure.add_cloud(active, seed)
        read_mounts.return_value = deepcopy(mounts)
        read_mounts.return_value["backrest"]["/userdata/cloud-history"] = bind(
            "/mirror"
        )
        read_mounts.return_value["cloud-sync"]["/history"] = bind("/mirror", True)
        with self.assertRaisesRegex(RuntimeError, "separate"):
            configure.add_cloud(active, seed)

    def test_bulk_in_a_separate_bind(self):
        self.mounts["rtorrent"]["/downloads"] = {
            "Source": "/srv/cloud/downloads",
            "RW": True,
        }
        self.mounts["backrest"]["/userdata/cloud"] = {
            "Source": "/srv/cloud",
            "RW": False,
        }
        paths = configure.sources(self.mounts, self.pgdata)
        appdata = {"id": "appdata", "paths": [str(configure.APPDATA)]}
        cloud = {"id": "cloud", "paths": ["/userdata/cloud"]}
        config = {"plans": [appdata, cloud]}
        configure.configure(config, paths)
        appdata["paths"].append("/userdata/cloud")
        with self.assertRaisesRegex(RuntimeError, "rtorrent:/downloads"):
            configure.configure(config, paths)

    @staticmethod
    def seed_profile():
        root = Path(__file__).resolve().parents[2]
        profile = runpy.run_path(str(root / "scripts/profile.py"))
        example = profile["profile"](root / "chezmoi.example.toml", "nas")
        seed = example["backrest_seed"] | {
            "repo_password": "synthetic\x1bsecret",
            "gatus_token": "synthetic",
        }
        seed["plans"].append(
            {"id": "flash", "paths": ["/userdata/boot/config"], "cron": "30 3 * * *"}
        )
        return profile, {
            "deploy_path": example["deploy_path"],
            "backrest": example["backrest"],
            "backrest_seed": seed,
            "backrest_mounts": example["backrest_mounts"],
        }

    def render_seed(self, **retention):
        profile, settings = self.seed_profile()
        seed = settings["backrest_seed"]
        seed["plans"][1].update(retention)
        profile["validate"](settings)
        with TemporaryDirectory() as work:
            files = profile["render"](settings, Path(work), Path(work))
        config = json.loads(files["backrest/config/config.json"]["contents"])
        self.assertEqual(config["repos"][0]["password"], seed["repo_password"])
        return config

    def test_seed_retention_only_defaults_missing_values(self):
        _, cloud, flash = self.render_seed(daily=1, weekly=0, monthly=0)["plans"]
        self.assertEqual(
            cloud["retention"]["policyTimeBucketed"],
            {"daily": 1, "weekly": 0, "monthly": 0},
        )
        self.assertEqual(
            flash["retention"]["policyTimeBucketed"],
            {"daily": 7, "weekly": 4, "monthly": 6},
        )
        profile, settings = self.seed_profile()
        for key in ("daily", "weekly", "monthly"):
            for value in (True, -1, 0.1, "1"):
                with (
                    self.subTest(key=key, value=value),
                    self.assertRaisesRegex(SystemExit, key),
                ):
                    settings["backrest_seed"]["plans"][2] = {
                        "id": "flash",
                        "paths": ["/userdata/boot/config"],
                        key: value,
                    }
                    profile["validate"](settings)

    def test_only_appdata_can_cover_its_tree_in_seed_and_live_plans(self):
        profile, settings = self.seed_profile()
        # An alternative mount may expose the database, its parent or part
        # of a nested dump tree outside the canonical path.
        aliases = {
            "/srv/apps/pg16": "/userdata/db",
            "/srv": "/userdata/srv",
            "/hdd/dumps/daily": "/userdata/daily",
        }
        settings["backrest"]["APPDATA_DIR"] = "/srv/apps"
        settings["deploy_path"] = "/srv/apps/homelab"
        settings["backrest_mounts"] = aliases | {
            "/hdd/dumps": "/userdata/appdata/exports"
        }
        self.mounts["backrest"].update(
            {
                target: {"Source": source, "RW": False}
                for source, target in aliases.items()
            }
        )
        self.mounts["backrest"]["/opt/quiesce"] = {
            "Source": "/srv/apps/homelab/backrest/bin",
            "RW": False,
        }
        paths = configure.sources(self.mounts, self.pgdata)
        root = str(configure.APPDATA)
        appdata = {"id": "appdata", "paths": [root]}
        other = {"id": "other", "paths": ["/userdata/boot/config"]}
        invalid = [
            [appdata | {"id": "renamed"}],
            [appdata, other, other],
            [appdata, appdata],
            [appdata | {"paths": ["/userdata/cloud"]}],
        ]
        for source in (
            root,
            "/",
            "/userdata",
            root + "/exports",
            "/userdata/./appdata/db",
            "/seed",
            "/opt/quiesce",
            "/userdata/db/base",
            "/userdata/srv",
            "/userdata/daily",
            "/userdata/boot/../appdata",
            "//userdata/appdata",
            "relative",
        ):
            invalid.append(
                [appdata, other | {"paths": ["/userdata/boot/config", source]}]
            )
        for plans in invalid:
            with self.subTest(plans=plans):
                settings["backrest_seed"]["plans"] = plans
                with self.assertRaises(SystemExit):
                    profile["validate"](settings)
                config = {"plans": deepcopy(plans)}
                with self.assertRaises(RuntimeError):
                    configure.configure(config, paths)
                self.assertEqual(config["plans"], plans)

        # Only the Quiesce setup command needs an appdata plan. Independent
        # jobs in a partial profile can still run without it.
        independent = [other, {"id": "cloud", "paths": [root + "-other"]}]
        settings["backrest_seed"]["plans"] = independent
        profile["validate"](settings)
        with self.assertRaisesRegex(RuntimeError, "appdata"):
            configure.configure({"plans": independent}, paths)
        configure.configure({"plans": [appdata, *independent]}, paths)

    def test_seed_reports_partial_snapshots_to_both_channels(self):
        config = self.render_seed()
        for plan in config["plans"]:
            with self.subTest(plan=plan["id"]):

                def matching(event):
                    return [
                        hook
                        for hook in plan["hooks"]
                        if "CONDITION_" + event in hook["conditions"]
                    ]

                notify, failure = matching("SNAPSHOT_WARNING")
                self.assertEqual(matching("SNAPSHOT_ERROR"), [notify, failure])
                self.assertEqual(matching("ANY_ERROR"), [notify])
                for hook in (notify, failure):
                    self.assertEqual(hook["onError"], "ON_ERROR_IGNORE")
                self.assertIn(".Error", notify["actionShoutrrr"]["template"])
                self.assertIn(".EventName", notify["actionShoutrrr"]["template"])
                (ok,) = matching("SNAPSHOT_SUCCESS")
                for hook, flag in [(ok, "true"), (failure, "false")]:
                    self.assertIn(
                        f"backrest_nas-{plan['id']}/external?success={flag}",
                        hook["actionCommand"]["command"],
                    )

    def test_warning_upgrade_changes_only_the_two_conditions_per_plan(self):
        seed = self.render_seed()
        active = deepcopy(seed)
        configure.configure(active, configure.sources(self.mounts, self.pgdata))
        for plan in active["plans"]:
            plan["schedule"]["cron"] = "0 6 * * *"
            for hook in plan["hooks"]:
                if hook["onError"] == "ON_ERROR_IGNORE":
                    del hook["onError"]  # omitted by Backrest GetConfig
        expected = deepcopy(active)
        for plan in active["plans"]:
            for hook in plan["hooks"]:
                if "CONDITION_SNAPSHOT_WARNING" in hook["conditions"]:
                    hook["conditions"].remove("CONDITION_SNAPSHOT_WARNING")
        for _ in range(2):
            configure.enable_warning_alerts(active, seed)
            self.assertEqual(active, expected)

    def test_warning_upgrade_preserves_operator_hooks(self):
        seed = self.render_seed()
        warning = "CONDITION_SNAPSHOT_WARNING"
        active = deepcopy(seed)
        for plan in active["plans"]:
            for hook in plan["hooks"]:
                if warning in hook["conditions"]:
                    hook["conditions"].remove(warning)
        appdata, cloud, flash = active["plans"]
        appdata["hooks"][-1]["actionCommand"]["command"] += " # customized"
        cloud["hooks"].append(
            {"conditions": [warning], "actionCommand": {"command": "custom"}}
        )
        flash["repo"] = "other"
        active["repos"][0]["hooks"] = [
            {"conditions": [warning], "actionShoutrrr": {"template": "custom"}}
        ]
        before = deepcopy(active)
        configure.enable_warning_alerts(active, seed)
        self.assertEqual(active, before)

    def test_new_appdata_seed_blocks_snapshots_until_configured(self):
        config = self.render_seed()
        plans = {p["id"]: p for p in config["plans"]}
        plan = plans["appdata"]
        blocker = plan["hooks"][0]
        self.assertEqual(blocker, configure.SEED_BLOCKER)
        self.assertNotIn(blocker, plans["cloud"]["hooks"])
        result = subprocess.run(
            ["/bin/sh", "-ec", blocker["actionCommand"]["command"]],
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"make backup.configure", result.stderr)

        paths = configure.sources(self.mounts, self.pgdata)
        before = deepcopy(plans)
        configure.configure(config, paths)
        self.assertNotIn(blocker, plan["hooks"])
        self.assertEqual(
            plan["hooks"][-1],
            configure.quiesce_hook("begin", "CONDITION_SNAPSHOT_START"),
        )
        self.assertEqual(plan["schedule"], before["appdata"]["schedule"])
        self.assertEqual(plans["cloud"], before["cloud"])
        installed = deepcopy(config)
        configure.configure(config, paths)
        self.assertEqual(config, installed)

    def test_custom_hooks_survive_setup_and_reconfiguration(self):
        old = "find /userdata/appdata/homelab-ready/current/.complete -type f"
        custom = {"actionCommand": {"command": old + " && check-space"}}
        edited = deepcopy(configure.SEED_BLOCKER)
        edited["actionCommand"]["command"] += "\n# operator check"
        plan = {
            "id": "appdata",
            "paths": [str(configure.APPDATA)],
            "hooks": [custom, edited],
        }
        paths = configure.sources(self.mounts, self.pgdata)
        configure.configure({"plans": [plan]}, paths)
        self.assertEqual(plan["hooks"][1:-1], [custom, edited])
        added = {"actionCommand": {"command": old}}
        plan["hooks"].insert(1, added)
        plan["excludes"].append("/userdata/appdata/miniflux/db")
        before = deepcopy(plan)
        configure.configure({"plans": [plan]}, paths)
        self.assertEqual(plan, before)

    def test_upgrade_preserves_other_plans_and_hooks(self):
        root = "/userdata/appdata"
        ping = {"conditions": ["CONDITION_SNAPSHOT_SUCCESS"]}
        old = {
            "actionCommand": {
                "command": "find " + root + "/homelab-ready/current/.complete -type f"
            }
        }
        legacy = "curl -fsS --max-time 1200 --unix-socket /run/backup-control/control.sock -X POST http://localhost/"
        stop, start = [
            {"actionCommand": {"command": legacy + op}} for op in ("stop", "start")
        ]
        notify = {
            "conditions": ["CONDITION_SNAPSHOT_ERROR", "CONDITION_ANY_ERROR"],
            "onError": "ON_ERROR_IGNORE",
            "actionShoutrrr": {"template": "failure"},
        }
        pre = {
            "conditions": ["CONDITION_SNAPSHOT_START"],
            "actionCommand": {"command": "check-space"},
        }
        plan = {
            "id": "appdata",
            "paths": [root],
            "hooks": [stop, start, old, pre, deepcopy(notify), ping],
            "excludes": [
                root + "/miniflux/db",
                root + "/miniflux/dumps/.base-*",
                root + "/rtorrent",
                root + "/gatus/data/data.db*",
                "custom",
            ],
        }
        config = {"plans": [plan, {"id": "cloud"}, {"id": "flash"}]}
        paths = configure.sources(self.mounts, self.pgdata)
        configure.configure(config, paths)
        first = deepcopy(config)
        configure.configure(config, paths)
        self.assertEqual(config, first)
        self.assertEqual(config["plans"][1:], [{"id": "cloud"}, {"id": "flash"}])
        self.assertEqual(plan["paths"], [root, "/data/config.json"])
        self.assertIn("custom", plan["excludes"])
        self.assertIn(root + "/settings", plan["excludes"])
        self.assertIn(root + "/status", plan["excludes"])
        self.assertNotIn(root + "/gatus/data/data.db*", plan["excludes"])
        self.assertFalse(any("/homelab/" in path for path in plan["excludes"]))
        self.assertIn(
            root + "/client/data/rtorrent/.session/rtorrent.lock", plan["excludes"]
        )
        self.assertNotIn(root + "/miniflux/db", plan["excludes"])
        self.assertNotIn(root + "/miniflux/dumps/.base-*", plan["excludes"])
        self.assertNotIn(root + "/rtorrent", plan["excludes"])
        end, *unchanged, begin = plan["hooks"]
        self.assertEqual(unchanged, [pre, notify, ping])
        for hook, action, event in [(begin, "begin", "START"), (end, "end", "END")]:
            self.assertEqual(hook["conditions"], ["CONDITION_SNAPSHOT_" + event])
            self.assertEqual(hook["onError"], "ON_ERROR_FATAL")
            command = hook["actionCommand"]["command"]
            self.assertTrue(
                command.startswith(
                    f"/opt/quiesce/quiesce {action} appdata --ticket /var/lib/backup-hooks/appdata.ticket"
                )
            )

    def test_conflicting_controller_is_rejected(self):
        for hook in [
            {"actionDocker": {}},
            {"actionCommand": {"command": "custom /run/backup-control/control.sock"}},
        ]:
            plan = {"id": "appdata", "paths": [str(configure.APPDATA)], "hooks": [hook]}
            before = deepcopy(plan)
            with self.assertRaisesRegex(RuntimeError, "conflicting"):
                configure.configure(
                    {"plans": [plan]}, configure.sources(self.mounts, self.pgdata)
                )
            self.assertEqual(plan, before)

    def test_repository_cannot_run_a_second_controller(self):
        paths = configure.sources(self.mounts, self.pgdata)
        plan = {"id": "appdata", "repo": "local", "paths": [str(configure.APPDATA)]}
        repo = {"id": "local"}
        config = {"plans": [plan], "repos": [repo]}
        begin = configure.quiesce_hook("begin", "CONDITION_SNAPSHOT_START")
        end = configure.quiesce_hook("end", "CONDITION_SNAPSHOT_END")
        end["onError"] = "ON_ERROR_IGNORE"
        for hook in [begin, end, {"actionDocker": {}}]:
            repo["hooks"] = [hook]
            before = deepcopy(config)
            with self.subTest(hook=hook):
                with self.assertRaisesRegex(RuntimeError, "conflicting"):
                    configure.configure(config, paths)
                self.assertEqual(config, before)

    def test_repository_hooks_cannot_preempt_end(self):
        paths = configure.sources(self.mounts, self.pgdata)
        plan = {"id": "appdata", "repo": "local", "paths": ["/userdata/appdata"]}
        repo = {"id": "local"}
        config = {"plans": [plan], "repos": [repo]}
        for event, policy in [
            ("SNAPSHOT_END", "FATAL"),
            ("SNAPSHOT_SUCCESS", "CANCEL"),
            ("SNAPSHOT_SKIPPED", "RETRY_1MINUTE"),
            ("SNAPSHOT_WARNING", "FATAL"),
            ("SNAPSHOT_ERROR", "FATAL"),
            ("ANY_ERROR", "CANCEL"),
        ]:
            hook = {
                "conditions": ["CONDITION_" + event],
                "onError": "ON_ERROR_" + policy,
            }
            repo["hooks"] = [hook]
            before = deepcopy(config)
            with (
                self.subTest(event=event),
                self.assertRaisesRegex(RuntimeError, "repository hook"),
            ):
                configure.configure(config, paths)
            self.assertEqual(config, before)

        config["repos"].append({"id": "other", "hooks": repo["hooks"]})
        repo["hooks"] = [
            {"conditions": ["CONDITION_SNAPSHOT_START"], "onError": "ON_ERROR_FATAL"},
            {"conditions": ["CONDITION_SNAPSHOT_END"], "onError": "ON_ERROR_IGNORE"},
            {"conditions": ["CONDITION_SNAPSHOT_SUCCESS"]},
        ]
        before = deepcopy(config["repos"])
        configure.configure(config, paths)
        self.assertEqual(config["repos"], before)

    def test_previous_end_hook_migrates_once_and_preserves_other_hooks(self):
        begin = configure.quiesce_hook("begin", "CONDITION_SNAPSHOT_START")
        previous = {
            "conditions": ["CONDITION_SNAPSHOT_END"],
            "onError": "ON_ERROR_FATAL",
            "actionCommand": {"command": configure.PREVIOUS_END_COMMAND},
        }
        ping = {"conditions": ["CONDITION_SNAPSHOT_SUCCESS"]}
        plan = {
            "id": "appdata",
            "paths": ["/userdata/appdata"],
            "hooks": [previous, ping, begin],
        }
        config = {"plans": [plan]}
        paths = configure.sources(self.mounts, self.pgdata)
        configure.configure(config, paths)
        upgraded = deepcopy(config)
        configure.configure(config, paths)
        self.assertEqual(config, upgraded)
        end = configure.quiesce_hook("end", "CONDITION_SNAPSHOT_END")
        self.assertEqual(plan["hooks"], [end, ping, begin])

        previous["actionCommand"]["command"] += "\ncheck-snapshot"
        plan["hooks"][0] = previous
        with self.assertRaisesRegex(RuntimeError, "conflicting"):
            configure.configure(config, paths)

    def test_begin_preserves_client_status_for_backrest(self):
        hook = configure.quiesce_hook("begin", "CONDITION_SNAPSHOT_START")
        command = hook["actionCommand"]["command"].replace(configure.CLIENT, "client")
        for code in (0, 1):
            with self.subTest(code=code):
                result = subprocess.run(
                    ["/bin/sh", "-c", f"client() {{ return {code}; }}\n" + command],
                    env={"PATH": "/nonexistent"},
                    capture_output=True,
                )
                self.assertEqual(result.returncode, code)
                self.assertFalse(result.stderr)

    def test_end_failure_notifies_and_stays_fatal(self):
        hook = configure.quiesce_hook("end", "CONDITION_SNAPSHOT_END")
        # Simulate both commands in an isolated shell without network access.
        command = hook["actionCommand"]["command"].replace(configure.CLIENT, "client")
        for code in (0, 1, 3):
            # A failed notification must preserve the original hook status.
            script = f'client() {{ return {code}; }}\ncurl() {{ echo "$@" >&2; return 7; }}\n'
            result = subprocess.run(
                ["/bin/sh", "-ec", script + command],
                env={"PATH": "/nonexistent"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, code)
            if code:
                self.assertIn("http://notify:8000/notify/homelab", result.stderr)
                self.assertIn("tag=primary", result.stderr)
                self.assertEqual(
                    "snapshot may be inconsistent" in result.stderr, code == 3
                )
                self.assertEqual("recovery failed" in result.stderr, code == 1)
            else:
                self.assertFalse(result.stderr)

    @patch.object(configure, "docker")
    def test_configuration_requires_idle_daemon_and_plan_preview(self, docker):
        docker.return_value = b'{"phase":"backing_up"}'
        with self.assertRaisesRegex(RuntimeError, "busy"):
            configure.check_quiesce()
        docker.assert_called_once()
        docker.reset_mock()
        plan = self.preview()
        docker.side_effect = [b'{"phase":"idle"}', b"", json.dumps(plan)]
        configure.check_quiesce()
        command = docker.call_args.args[0]
        self.assertEqual(command[:3], ["exec", "backrest", "curl"])
        self.assertIn("--unix-socket", command)
        self.assertIn(configure.CONTROL, command)
        self.assertEqual(command[-1], "http://localhost/v1/plans/appdata")

    @staticmethod
    def preview():
        return {
            "hook_owner": {"name": "backrest", "state": "running"},
            "rows": [
                {
                    "container": "miniflux-db",
                    "stop_wave": 2,
                    "start_wave": 1,
                    "ready": "healthy",
                },
                {"container": "miniflux", "stop_wave": 1, "start_wave": 2},
                {"container": "miniflux-db-dump", "stop_wave": 1, "start_wave": 2},
                {"container": "rtorrent"},
                {"container": "beszel"},
                {"container": "beszel-agent"},
            ],
        }

    def test_live_plan_allows_additional_containers(self):
        plan = self.preview()
        plan["rows"].append({"container": "extra"})
        configure.check_live_plan(plan)

    def test_refuse_incomplete_or_misordered_live_plan(self):
        plan = self.preview()
        for row in plan["rows"]:
            incomplete = deepcopy(plan)
            incomplete["rows"].remove(row)
            with (
                self.subTest(missing=row["container"]),
                self.assertRaises(RuntimeError),
            ):
                configure.check_live_plan(incomplete)
        for index, field, value in (
            (0, "ready", "running"),
            (1, "stop_wave", 2),
            (2, "start_wave", 1),
            (1, "start_wave", "2"),
            (0, "start_wave", True),
        ):
            invalid = deepcopy(plan)
            invalid["rows"][index][field] = value
            with (
                self.subTest(field=field, value=value),
                self.assertRaises(RuntimeError),
            ):
                configure.check_live_plan(invalid)
        for owner in (
            None,
            {},
            {"name": "other", "state": "running"},
            {"name": "backrest", "state": "exited"},
        ):
            with self.subTest(owner=owner), self.assertRaises(RuntimeError):
                configure.check_live_plan({**plan, "hook_owner": owner})
        for rows in (None, {}, [{}], plan["rows"] * 2):
            with self.subTest(rows=rows), self.assertRaises(RuntimeError):
                configure.check_live_plan({**plan, "rows": rows})
