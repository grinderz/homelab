"""Check native HTTPS and DNS monitoring without running services."""

import base64
import re
import runpy
import tempfile
import tomllib
import unittest
from pathlib import Path

PROFILE = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/profile.py")
)
PROVIDER = {"provider": "resolver-1", "ips": ["192.0.2.2", "192.0.2.1"]}
CHECK = {"name": "resolver", "group": "internet", "interval": "10m", "doh": PROVIDER}
HTTP = {"name": "web", "group": "apps", "url": "https://example.invalid/health"}


class DohProfileTest(unittest.TestCase):
    def test_example_has_one_container_and_six_distinct_checks(self):
        root = PROFILE["ROOT"]
        example = tomllib.loads((root / "chezmoi.example.toml").read_text())
        settings = example["data"]["hosts"]["nas"]
        monitor = PROFILE["gatus_monitor"](settings)
        checks = [e for e in monitor["endpoints"] if e["group"] == "internet"]
        self.assertEqual(len(checks), 6)
        self.assertEqual(len({e["name"] for e in checks}), 6)
        self.assertTrue(all(e["interval"] == "10m" for e in checks))
        dns = [e for e in checks if "dns" in e]
        self.assertEqual({e["url"] for e in dns}, {"77.88.8.8", "77.88.8.1"})
        for check in dns:
            self.assertEqual(check["name"], f"yandex-dns-{check['url']}")
            self.assertEqual(check["dns"]["query_type"], "A")
            self.assertEqual(
                check["conditions"], ["[DNS_RCODE] == NOERROR", "len([BODY]) > 0"]
            )
        doh = [e for e in checks if "doh" in e]
        self.assertEqual(
            {e["url"].split("/")[2] for e in doh},
            {"8.8.8.8", "8.8.4.4", "1.1.1.1", "1.0.0.1"},
        )
        for check in doh:
            ip = check["url"].split("/")[2]
            self.assertEqual(check["name"], f"{check['doh']['provider']}-doh-{ip}")
        compose = (root / "gatus/compose.yaml").read_text()
        self.assertNotIn("doh-probe", compose)
        self.assertEqual(compose.count("image:"), 1)

    def settings(self, *endpoints, **options):
        return {
            "gatus": {"DATA_DIR": "/srv/gatus"},
            "gatus_monitor": {
                "endpoints": list(endpoints),
                "token": "synthetic-token",
                "external": [{"group": "jobs", "name": "backup", "heartbeat": "1d"}],
                **options,
            },
        }

    def render(self, *endpoints, **options):
        settings = self.settings(*endpoints, **options)
        with tempfile.TemporaryDirectory() as work:
            files = PROFILE["render"](settings, Path(work), Path(work))
        env = files["gatus/.env"]["contents"]
        yaml = files["gatus/config/config.yaml"]["contents"]
        self.assertIn("synthetic-token", yaml)
        self.assertNotIn("synthetic-token", env)
        return env, yaml

    def test_one_https_request_per_address_in_a_single_stack(self):
        env, yaml = self.render(
            CHECK | {"failure_threshold": 4},
            HTTP | {"headers": {"X-Check": "private-header"}},
            doh={"query_name": "A.Example.NET", "timeout_ms": 2400},
        )
        self.assertNotIn("DOH_CONFIG", env)
        self.assertNotIn("private-header", env)
        self.assertIn("private-header", yaml)
        self.assertIn(HTTP["url"], yaml)
        self.assertEqual(yaml.count("ignore-redirect: true"), 2)
        self.assertEqual(yaml.count("timeout: 2400ms"), 2)
        self.assertEqual(yaml.count("application/dns-message"), 2)
        self.assertEqual(yaml.count("interval: 10m"), 2)
        self.assertEqual(yaml.count("failure-threshold: 4"), 2)
        expected = bytes.fromhex(
            "000001000001000000000000 0161 076578616d706c65 036e6574 00 00010001"
        )
        urls = re.findall(r'https://([0-9.]+)/dns-query[?]dns=([^"]+)', yaml)
        self.assertEqual([ip for ip, _ in urls], PROVIDER["ips"])
        for ip, encoded in urls:
            self.assertIn(f"name: resolver-{ip}", yaml)
            self.assertNotIn("=", encoded)
            self.assertEqual(base64.urlsafe_b64decode(encoded + "==="), expected)
        self.assertEqual(yaml.count(f"len([BODY]) > {len(expected)}"), 2)
        self.assertNotIn("doh-probe", yaml)

    def test_expansion_keeps_profile_order_and_appends_daily_reports(self):
        daily = {"group": "jobs", "name": "backup", "heartbeat": "daily"}
        hourly = {"group": "jobs", "name": "sync", "heartbeat": "1h"}
        settings = self.settings(HTTP, CHECK, external=[hourly, daily])
        monitor = PROFILE["gatus_monitor"](settings)
        self.assertEqual(
            [check["name"] for check in monitor["endpoints"]],
            ["web", "resolver-192.0.2.2", "resolver-192.0.2.1", "backup-report"],
        )
        self.assertEqual(monitor["external"], [hourly, daily])

    def test_defaults_and_profiles_without_doh(self):
        _, yaml = self.render({k: v for k, v in CHECK.items() if k != "interval"})
        self.assertIn("?dns=AAABAAABAAAAAAAAB2V4YW1wbGUDY29tAAABAAE", yaml)
        self.assertIn("timeout: 6000ms", yaml)
        self.assertIn("interval: 10m", yaml)
        self.assertIn("len([BODY]) > 29", yaml)
        env, yaml = self.render(HTTP)
        self.assertNotIn("DOH_CONFIG", env)
        self.assertIn(HTTP["url"], yaml)
        self.assertNotIn("ignore-redirect", yaml)
        _, yaml = self.render(
            HTTP
            | {"url": "192.0.2.1", "dns": {"query_name": "a.test", "query_type": "A"}}
        )
        self.assertNotIn("ignore-redirect", yaml)
        self.assertIn("[DNS_RCODE] == NOERROR", yaml)

    def test_reject_ambiguous_checks_and_invalid_providers(self):
        cases = [
            self.settings(),
            self.settings(HTTP | {"url": " "}),
            self.settings(CHECK, CHECK),
            self.settings(CHECK | {"url": HTTP["url"]}),
            self.settings(CHECK | {"dns": {}}),
            self.settings(CHECK | {"headers": {"Authorization": "private"}}),
            self.settings(CHECK | {"conditions": []}),
            self.settings(HTTP | {"url": "http://doh-probe:8080/legacy"}),
            self.settings(CHECK) | {"gatus": {"DOH_CONFIG": "shadow"}},
        ]
        for override in [
            {"provider": "name/path"},
            {"provider": "Upper"},
            {"ips": []},
            {"ips": ["192.0.2.1", "192.0.2.1"]},
            {"ips": ["::1"]},
            {"ips": [1]},
            {"ips": ["example.org"]},
            {"ips": "192.0.2.1"},
            {"extra": "synthetic-token"},
        ]:
            cases.append(self.settings(CHECK | {"doh": PROVIDER | override}))
        for settings in cases:
            with self.subTest(settings=settings):
                with self.assertRaises(SystemExit) as exc:
                    PROFILE["gatus_monitor"](settings)
                self.assertNotIn("synthetic-token", str(exc.exception))

    def test_unique_keys_include_generated_names_and_external_endpoints(self):
        duplicate = HTTP | {"name": "RESOLVER_192-0-2-1", "group": "Internet"}
        for settings in (
            self.settings(CHECK, duplicate),
            self.settings(CHECK, external=[duplicate]),
        ):
            with self.assertRaisesRegex(SystemExit, "Duplicate Gatus"):
                PROFILE["gatus_monitor"](settings)
        with self.assertRaisesRegex(SystemExit, "name"):
            PROFILE["gatus_monitor"](self.settings({"doh": PROVIDER}))

    def test_active_only_monitor_needs_no_token_or_external_list(self):
        settings = self.settings(HTTP)
        del settings["gatus_monitor"]["external"], settings["gatus_monitor"]["token"]
        with tempfile.TemporaryDirectory() as work:
            files = PROFILE["render"](settings, Path(work), Path(work))
        yaml = files["gatus/config/config.yaml"]["contents"]
        self.assertIn(HTTP["url"], yaml)
        self.assertNotIn("token:", yaml)

    def test_reject_invalid_doh_options(self):
        invalid = [{"unknown": "ignored?"}]
        invalid.extend({"timeout_ms": n} for n in (True, 0, 9001, 1200.0, "6000"))
        invalid.extend(
            {"query_name": name}
            for name in ("", "a..b", "a.", "-a", "a-", "é", "a" * 64, "a." * 127 + "b")
        )
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(SystemExit):
                PROFILE["gatus_monitor"](self.settings(CHECK, doh=options))
