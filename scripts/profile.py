"""Render one server profile with chezmoi, keeping secrets out of diagnostics."""

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import quote, urlsplit

# The standalone entry point runs under python -I, just like deploy.py.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backrest_auth import seed_auth
from backrest_plans import (
    APPDATA,
    BASE_MOUNTS,
    CHECKOUT_MOUNTS,
    KOMODO,
    check_seed,
    komodo_mounts,
    overlaps,
    with_komodo,
)
from komodo_check import IMAGES, QUIESCE_GUARD

ROOT = Path(__file__).resolve().parents[1]
STACKS = (
    "backrest",
    "beszel",
    "cloud-sync",
    "gatus",
    "komodo",
    "miniflux",
    "notify",
    "rtorrent",
)
KOMODO_SYSTEM_DIRS = (
    "/bin",
    "/boot",
    "/config",
    "/dev",
    "/etc",
    "/lib",
    "/lib32",
    "/lib64",
    "/libx32",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/sys",
    "/usr",
    "/var/cache",
    "/var/lib/containerd",
    "/var/lib/docker",
    "/var/lock",
    "/var/log",
    "/var/run",
    "/var/spool",
)


def merge(base, override):
    """Merge tables recursively. A host replaces each array as a whole."""
    result = base.copy()
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            value = merge(base[key], value)
        result[key] = value
    return result


def valid_deploy_path(directory):
    # Even with protected arguments rsync can expand remote wildcards.
    # The SSH commands also use this path inside double quotes.
    return (
        isinstance(directory, str)
        and directory.startswith("/")
        and bool(directory.strip("/"))
        and not {".", ".."}.intersection(directory.split("/"))
        and not re.search(
            r"""[\x00-\x1f\x7f-\x9f\u2028\u2029\[\]*?\\'"$`]""", directory
        )
    )


def profile(path, name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
        raise SystemExit(
            "Set HOST to a profile name (lowercase letters, digits, - and _)"
        )
    try:
        path = path.resolve(strict=True)
        if path.is_relative_to(ROOT) and path != ROOT / "chezmoi.example.toml":
            raise SystemExit("Keep the private HOMELAB_CONFIG outside the checkout")
        data = tomllib.loads(path.read_text())["data"]
        selected = data["hosts"][name]
        # Never inherit a deployment destination from another host.
        server, directory = selected["deploy_host"], selected["deploy_path"]
        settings = merge(data.get("defaults", {}), selected)
        # Privileged per-host options must never travel to a different host.
        if "admin_entry" in data.get("defaults", {}).get("backrest_seed", {}):
            raise SystemExit("Set backrest_seed.admin_entry on the selected host only")
        seed = settings.get("backrest_seed")
        if isinstance(seed, dict) and "auto_initialize" not in selected.get(
            "backrest_seed", {}
        ):
            seed.pop("auto_initialize", None)
        # Neither the agent's access to stacks nor Backrest's access to
        # its identity may be granted by shared defaults.
        for field in ("komodo_stacks", "komodo_images", "backrest_komodo"):
            if field not in selected:
                settings.pop(field, None)
            else:
                # Never merge a partial image policy with shared defaults.
                settings[field] = selected[field]
    except OSError, KeyError, TypeError, AttributeError, ValueError:
        raise SystemExit(
            f"Check HOMELAB_CONFIG and [data.hosts.{name}] with deploy_host and deploy_path"
        ) from None
    if not isinstance(server, str) or not re.fullmatch(
        r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", server
    ):
        raise SystemExit("Invalid deploy_host, use an SSH alias")
    if not valid_deploy_path(directory):
        raise SystemExit("Invalid deploy_path, use a dedicated absolute path")
    return settings


def image_sources(settings):
    """Map each opted-in project to its trusted public repo."""
    if "komodo_images" not in settings:
        return {}
    policy = settings["komodo_images"]
    if not isinstance(policy, dict) or set(policy) != {"repo", "stacks"}:
        raise SystemExit("Set repo and stacks together in komodo_images")
    repo, selected = policy["repo"], policy["stacks"]
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*", repo
    ):
        raise SystemExit("Set komodo_images.repo to a public GitHub owner/repository")
    managed = settings.get("komodo_stacks", [])
    if (
        not isinstance(selected, list)
        or not selected
        or not isinstance(managed, list)
        or any(
            not isinstance(name, str) or name not in IMAGES or name not in managed
            for name in selected
        )
        or len(selected) != len(set(selected))
    ):
        raise SystemExit(
            "Select unique managed projects in komodo_images.stacks from "
            + ", ".join(IMAGES)
        )
    return dict.fromkeys(selected, repo)


def komodo_stacks(settings):
    """Return the host's explicit selection in order, or no management mounts."""
    stacks = settings.get("komodo_stacks", [])
    if not isinstance(stacks, list):
        raise SystemExit("Set komodo_stacks to a list of active stack names")
    image_sources(settings)
    if not stacks:
        return ()
    active = {
        name
        for name in STACKS
        if isinstance(values := settings.get(name.replace("-", "_")), dict) and values
    }
    if "komodo" not in active:
        raise SystemExit("Configure Komodo before selecting komodo_stacks")
    active.remove("komodo")
    if any(not isinstance(stack, str) or stack not in active for stack in stacks):
        raise SystemExit("Select only active stacks other than Komodo in komodo_stacks")
    if len(set(stacks)) != len(stacks):
        raise SystemExit("Remove duplicate entries from komodo_stacks")
    if (
        "backrest" in active
        and "backrest" not in stacks
        and not QUIESCE_GUARD.keys().isdisjoint(stacks)
    ):
        raise SystemExit("Include backrest in komodo_stacks for the Quiesce checks")

    # Periphery runs Compose inside its container, with identical absolute
    # paths on the host. Do not mount over its keys, socket or system files.
    directory = settings.get("deploy_path")
    if not valid_deploy_path(directory) or not re.fullmatch(
        r"(?:/[A-Za-z0-9._-]+)+", directory
    ):
        raise SystemExit("Use a canonical ASCII deploy_path for komodo_stacks")
    deploy = Path(directory)
    if any(deploy.is_relative_to(path) for path in KOMODO_SYSTEM_DIRS):
        raise SystemExit("Keep komodo_stacks deploy_path outside system directories")
    return tuple(stacks)


def host_directory(value, label, *, yaml=False):
    # Quoted YAML preserves spaces and '#'. Dotenv may trim comments.
    # Both formats expand dollar signs.
    if (
        not isinstance(value, str)
        or Path(value).anchor != "/"
        or ".." in Path(value).parts
        or re.search(r"[\x00-\x1f\x7f$]|\{\{passp:", value)
        or (not yaml and (value != value.strip() or re.search(r"\s#", value)))
    ):
        raise SystemExit(f"Use a literal absolute directory for {label}")
    return Path(value)


def extra_mounts(settings):
    disks = settings.get("beszel_extra_fs", {}) if "beszel" in settings else {}
    if not isinstance(disks, dict):
        raise SystemExit("Invalid beszel_extra_fs table")
    for label, source in disks.items():
        if (
            not label.strip()
            or label in (".", "..")
            or re.search(r"[/\x00-\x1f\x7f$]", label)
        ):
            raise SystemExit(
                "Use a single directory name for each beszel_extra_fs label"
            )
        host_directory(source, "beszel_extra_fs", yaml=True)

    mounts = settings.get("backrest_mounts", {}) if "backrest" in settings else {}
    if not isinstance(mounts, dict):
        raise SystemExit("Invalid backrest_mounts table")
    # A nested bind can mask the hook executable or a repository file.
    # Only the appdata tree accepts submounts, e.g. the dump disk.
    reserved = {
        *BASE_MOUNTS,
        *CHECKOUT_MOUNTS,
        "/run/quiesce",
        "/var/lib/backup-hooks",
        "/etc/localtime",
    } - {str(APPDATA)}
    targets = {Path("/"), APPDATA}
    sources = []
    for source, target in mounts.items():
        destination = host_directory(target, "backrest_mounts target", yaml=True)
        if (
            destination in targets
            or any(destination.is_relative_to(root) for root in reserved)
            or settings.get("backrest_komodo")
            and overlaps(destination, KOMODO)
        ):
            raise SystemExit(
                "Use distinct backrest_mounts targets outside reserved paths"
            )
        targets.add(destination)
        sources.append(
            ("backrest_mounts", host_directory(source, "backrest_mounts", yaml=True))
        )
    return sources


def validate_storage(settings):
    komodo_stacks(settings)
    # Check host paths without resolving them on the workstation. Linux
    # treats two leading slashes as one, whereas pathlib preserves them.
    deploy = Path("/") / settings["deploy_path"].lstrip("/")
    protected = []
    cloud = {}
    komodo = {}
    for stack in STACKS:
        values = settings.get(stack.replace("-", "_"), {})
        if not isinstance(values, dict):
            raise SystemExit(f"Invalid {stack} settings")
        for var, value in values.items():
            if var == "ZONEINFO_DIR" or not var.endswith(("_DIR", "_ROOT_DIRECTORY")):
                continue
            path = host_directory(value, f"{stack} {var}")
            # Only the read-only appdata snapshot root may contain the checkout.
            appdata_root = stack == "backrest" and var == "APPDATA_DIR"
            if path.is_relative_to(deploy) or (
                not appdata_root and deploy.is_relative_to(path)
            ):
                raise SystemExit(f"Keep {stack} {var} separate from deploy_path")
            if stack == "komodo":
                komodo[var] = path
            elif stack == "cloud-sync":
                cloud[var] = path
            else:
                protected.append((f"{stack} {var}", path))

    # rclone starts before backup.configure. A sync can move other data
    # into history, where retention eventually removes it.
    for var, path in cloud.items():
        for label, root in protected:
            if overlaps(path, root):
                raise SystemExit(f"Keep cloud-sync {var} separate from {label}")
        protected.append((f"cloud-sync {var}", path))

    # Read-only Backrest mounts can intentionally expose both cloud trees.
    protected.extend(extra_mounts(settings))
    # Check custom binds before adding the two narrowly scoped read-only
    # sources. A custom mount must never expose the live DB or Core keys.
    komodo_mounts(settings)
    for var, path in komodo.items():
        # Periphery uses the same path on the host and in the container.
        # Duplicate Compose targets can silently replace its key mount.
        if var == "PERIPHERY_ROOT_DIRECTORY":
            for target in map(
                Path, ("/config/keys", "/var/run/docker.sock", "/run/docker.sock")
            ):
                if overlaps(path, target):
                    raise SystemExit(f"Keep komodo {var} separate from {target}")
        for label, root in protected:
            if overlaps(path, root):
                raise SystemExit(f"Keep komodo {var} separate from {label}")
        protected.append((f"komodo {var}", path))


def validate(settings):
    enabled = []
    for stack in STACKS:
        key = stack.replace("-", "_")
        if key not in settings:
            continue
        enabled.append(stack)
        values = settings[key]
        if not isinstance(values, dict) or not values:
            raise SystemExit(f"Empty or invalid {key} settings")
        for variable, value in values.items():
            if (
                not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", variable)
                or not isinstance(value, (str, int, float))
                or any(c in str(value) for c in "\n\r\0")
            ):
                raise SystemExit(f"Invalid environment entry for {stack}")
        # Keep the list of required paths in Compose itself. An explicitly
        # empty WEB_BIND remains meaningful and is not a required variable.
        compose = (ROOT / stack / "compose.yaml").read_text()
        if stack == "komodo" and values.keys() - set(re.findall(r"\$\{(\w+)", compose)):
            raise SystemExit("Use only Komodo settings referenced in compose.yaml")
        if stack == "notify" and "APPRISE_WORKER_COUNT" in values:
            if not re.fullmatch(r"[1-9][0-9]*", str(values["APPRISE_WORKER_COUNT"])):
                raise SystemExit("Set APPRISE_WORKER_COUNT to a positive integer")
        required = set(re.findall(r"\$\{(\w+):\?", compose))
        if stack == "miniflux":
            required.add("DB_PASSWORD")
        for var in sorted(required):
            if not str(values.get(var, "")).strip():
                raise SystemExit(f"Missing {stack} setting {var}")
    if not enabled:
        raise SystemExit("No stacks enabled in the selected profile")
    validate_storage(settings)
    if "backrest" in enabled:
        try:
            check_seed(with_komodo(settings))
        except RuntimeError as err:
            raise SystemExit(str(err)) from None
        if not isinstance(
            settings["backrest_seed"].get("auto_initialize", False), bool
        ):
            raise SystemExit("Set backrest_seed.auto_initialize to true or false")
    return enabled


def gatus_key(endpoint):
    # Match config/key/key.go for both API URLs and collision detection.
    if not isinstance(endpoint, dict):
        raise SystemExit("Invalid gatus_monitor endpoint")
    group, name = endpoint.get("group"), endpoint.get("name")
    if not isinstance(group, str) or not isinstance(name, str) or not name.strip():
        raise SystemExit("Set the group and name of each Gatus endpoint")

    def sanitize(part):
        # Go's strings.ToLower maps each rune independently. Python's
        # whole-string lower() uses final sigma and expands İ to i + dot.
        lower = "".join(char.lower()[0] for char in part.strip())
        return re.sub(r"[/_., #+&]", "-", lower)

    return sanitize(group) + "_" + sanitize(name)


def gatus_keys(endpoints):
    keys = [gatus_key(e) for e in endpoints]
    if len(set(keys)) != len(keys):
        raise SystemExit("Duplicate Gatus endpoint key. Check groups and names")
    return keys


def backrest_reports(seed):
    # Backrest can report to a Gatus instance outside this profile. Keep the
    # plan IDs intact and normalize only the URL path used by the hooks.
    host = seed.get("host")
    if not isinstance(host, str) or not host.strip():
        raise SystemExit("Set backrest_seed.host for Gatus reports")
    plans = seed["plans"]
    keys = gatus_keys(
        {"group": "backrest", "name": f"{host}-{plan['id']}"} for plan in plans
    )
    return seed | {
        "auth": seed_auth(seed),
        "plans": [
            plan | {"gatus_key": quote(key, safe="")} for plan, key in zip(plans, keys)
        ],
    }


def doh_query(options):
    if not isinstance(options, dict) or options.keys() - {"query_name", "timeout_ms"}:
        raise SystemExit("Invalid gatus_monitor.doh settings")
    query = options.get("query_name", "example.com")
    timeout = options.get("timeout_ms", 6000)
    if (
        not isinstance(query, str)
        or len(query) > 253
        or not all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in query.split(".")
        )
    ):
        raise SystemExit("Invalid gatus_monitor.doh.query_name")
    if type(timeout) is not int or not 1 <= timeout <= 9000:
        raise SystemExit("Set gatus_monitor.doh.timeout_ms to 1..9000")

    # RFC 8484 GET uses an unpadded base64url DNS message. Request one
    # recursive IN A lookup with ID zero, the same packet for every IP.
    packet = bytearray.fromhex("0000 0100 0001 0000 0000 0000")
    for label in query.lower().split("."):
        packet.append(len(label))
        packet.extend(label.encode("ascii"))
    packet.extend(bytes.fromhex("00 0001 0001"))
    return packet, timeout


def doh_addresses(endpoint, providers):
    """Validate one provider and keep its addresses in profile order."""
    if not isinstance(endpoint.get("name"), str) or not endpoint["name"].strip():
        raise SystemExit("Set a name for each DoH endpoint")
    doh = endpoint["doh"]
    if (
        {"url", "dns", "headers", "conditions"} & endpoint.keys()
        or not isinstance(doh, dict)
        or doh.keys() != {"provider", "ips"}
    ):
        raise SystemExit("DoH checks generate their own URL, headers and conditions")
    provider, ips = doh["provider"], doh["ips"]
    if (
        not isinstance(provider, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", provider)
        or provider in providers
    ):
        raise SystemExit("Invalid or duplicate DoH provider")
    if (
        not isinstance(ips, list)
        or not ips
        or not all(isinstance(ip, str) for ip in ips)
    ):
        raise SystemExit("Set DoH ips to a nonempty list of IPv4 addresses")
    try:
        addresses = {IPv4Address(ip) for ip in ips}
    except ValueError:
        raise SystemExit("Invalid DoH IPv4 address") from None
    if len(addresses) != len(ips):
        raise SystemExit("Duplicate DoH IPv4 address for one provider")
    providers.add(provider)
    return ips


def gatus_endpoints(endpoints, packet):
    encoded = base64.urlsafe_b64encode(packet).rstrip(b"=").decode("ascii")
    providers = set()
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            raise SystemExit("Invalid gatus_monitor endpoint")
        if "doh" not in endpoint:
            url = endpoint.get("url")
            if not isinstance(url, str) or not url.strip():
                raise SystemExit("Set a nonempty URL for each regular Gatus endpoint")
            if urlsplit(url).hostname == "doh-probe":
                raise SystemExit(
                    "Replace each doh-probe URL with a doh provider and ips"
                )
            yield endpoint
            continue
        for ip in doh_addresses(endpoint, providers):
            yield endpoint | {
                "name": f"{endpoint['name']}-{ip}",
                "interval": endpoint.get("interval", "10m"),
                "url": f"https://{ip}/dns-query?dns={encoded}",
                "headers": {"Accept": "application/dns-message"},
                # Check for more than an echoed question. Gatus has no
                # DNS decoder for HTTP bodies and cannot check RCODE here.
                "conditions": ["[STATUS] == 200", f"len([BODY]) > {len(packet)}"],
            }


def daily_report_checks(external):
    for job in external:
        key = gatus_key(job)
        if job.get("heartbeat") != "daily":
            continue
        # History counts failures too. A failed job still sent its report.
        # Nine empty polls span eight intervals, allowing two hours of grace.
        yield {
            "group": job["group"],
            "name": job["name"] + "-report",
            "url": "http://127.0.0.1:8080/api/v1/endpoints/"
            + quote(key, safe="")
            + "/response-times/24h/history",
            "conditions": ["[STATUS] == 200", "len([BODY].timestamps) > 0"],
            "interval": "15m",
            "failure_threshold": 9,
            "success_threshold": 1,
        }


def gatus_monitor(settings):
    """Expand DoH addresses and daily report checks into native Gatus endpoints."""
    if "DOH_CONFIG" in settings["gatus"]:
        raise SystemExit("Set DoH checks in gatus_monitor instead of gatus.DOH_CONFIG")
    monitor = settings.get("gatus_monitor")
    if (
        not isinstance(monitor, dict)
        or not isinstance(monitor.get("endpoints"), list)
        or not monitor["endpoints"]
    ):
        raise SystemExit("Configure at least one active Gatus endpoint")
    external = monitor.get("external", [])
    if not isinstance(external, list):
        raise SystemExit("Invalid gatus_monitor.external settings")

    packet, timeout = doh_query(monitor.get("doh", {}))
    endpoints = list(gatus_endpoints(monitor["endpoints"], packet))
    endpoints.extend(daily_report_checks(external))
    gatus_keys(endpoints + external)
    return monitor | {
        "endpoints": endpoints,
        "external": external,
        "doh": {"timeout_ms": timeout},
    }


def safe_dir(path):
    if not path.is_absolute():
        raise SystemExit("Use absolute XDG directories")
    # The XDG base itself can be a symlink. Profiles below it must be distinct.
    for entry in (path.parent.parent, path.parent, path):
        if entry.is_symlink() or (entry.exists() and not entry.is_dir()):
            raise SystemExit(f"Refusing a linked or invalid directory: {entry}")


def template_source(settings, work):
    source = ROOT / "chezmoi"
    filters = settings.get("cloud_sync_filters", {})
    if "cloud_sync" not in settings or filters == {}:
        return source
    if not isinstance(filters, dict):
        raise SystemExit("Set cloud_sync_filters to a table of rule lists")
    remotes = settings["cloud_sync"].get("REMOTES")
    if not remotes:
        compose = (ROOT / "cloud-sync/compose.yaml").read_text()
        default = re.search(r"\$\{REMOTES:-([^}]+)\}", compose)
        if not default:
            raise SystemExit("Set REMOTES before configuring cloud_sync_filters")
        remotes = default[1]
    names = str(remotes).split()
    if len({name.casefold() for name in names}) != len(names):
        raise SystemExit("Use distinct REMOTES names for cloud_sync_filters")
    for name, rules in filters.items():
        if name not in names or not re.fullmatch(r"[\w][\w.-]*", name):
            raise SystemExit(
                "Use a simple remote name from REMOTES for each cloud_sync_filters key"
            )
        if not isinstance(rules, list) or not all(
            isinstance(rule, str) and not re.search(r"[\r\n\0]", rule) for rule in rules
        ):
            raise SystemExit(
                "Use a list of single-line rules for each cloud_sync_filters entry"
            )

    # chezmoi renders one target per source. Reuse one template for every
    # requested filter, including empty lists that clear old remote rules.
    # literal_ keeps names such as dot_photos intact on the destination.
    source = shutil.copytree(
        source,
        work / "source",
        symlinks=True,
        ignore=shutil.ignore_patterns(".claude", ".codex"),
    )
    folder = source / "cloud-sync" / "config"
    if folder.parent.is_symlink() or folder.is_symlink():
        raise SystemExit("Use regular directories for cloud-sync filter templates")
    folder.mkdir(exist_ok=True)
    template = source / ".chezmoitemplates" / "rclone-filter"
    for name in filters:
        with (folder / f"private_literal_{name}.filter.tmpl").open("xb") as target:
            target.write(template.read_bytes())
    return source


def render(settings, destination, state, apply=False):
    if "gatus" in settings:
        settings = settings | {"gatus_monitor": gatus_monitor(settings)}
    if "backrest" in settings:
        settings = with_komodo(settings)
        settings = settings | {
            "backrest_seed": backrest_reports(settings["backrest_seed"])
        }
    cloud = settings.get("cloud_sync", {})
    if re.search(
        r"/api/v1/endpoints/.*%s.*/external$", str(cloud.get("HEARTBEAT_URL", ""))
    ):
        # sync.sh normalizes this slot even for a remote Gatus server.
        gatus_keys(
            {"group": "cloud-sync", "name": name}
            for name in str(cloud.get("REMOTES", "")).split()
        )
    # Pass data by private file, never in argv. Only the selected profile is
    # exposed to the templates. Do not load desktop settings or hooks.
    with tempfile.TemporaryDirectory() as work:
        source = template_source(settings, Path(work))
        config = Path(work) / "config.json"
        config.write_text(
            json.dumps({"data": {"homelab": settings, "stackNames": STACKS}})
        )
        command = [
            "chezmoi",
            "--config",
            str(config),
            "--source",
            str(source),
            "--destination",
            str(destination),
            "--persistent-state",
            str(state / "chezmoi.boltdb" if apply else Path(work) / "preview.db"),
        ]
        if apply:
            # Keep conflict prompts interactive. Never select overwrite on
            # behalf of the user. Check the complete render before this step.
            subprocess.run([*command, "apply"], check=True)
            return
        result = subprocess.run(
            [*command, "dump", "--format", "json", "--include", "files"],
            capture_output=True,
        )
        if result.returncode:
            # chezmoi can include secret values in template errors. Only
            # report our fixed bootstrap messages, never text from stderr.
            if "komodo" in settings:
                for reason in (
                    "Invalid Komodo administrator name",
                    "Invalid Komodo administrator password",
                    "Invalid Komodo JWT secret",
                    "Missing Komodo database password",
                ):
                    if result.stderr.rstrip().endswith(
                        f"error calling fail: {reason}".encode()
                    ):
                        raise SystemExit(reason)
            raise SystemExit(
                "Rendering failed. Check profile fields, passp or pass access and templates."
            )
        return json.loads(result.stdout)


def compare(destination, expected):
    changes = {}
    actual = set()
    if destination.exists():
        for path in destination.rglob("*"):
            rel = path.relative_to(destination).as_posix()
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise SystemExit("Refusing a linked or special file under the profile")
            if path.is_file():
                actual.add(rel)
    for name in sorted(actual - expected.keys()):
        changes[name] = "unmanaged"
    for name, info in sorted(expected.items()):
        path = destination / name
        if name not in actual:
            changes[name] = "missing"
        elif path.stat().st_nlink != 1:
            raise SystemExit(f"Refusing a hard link: {name}")
        elif path.read_bytes() != info["contents"].encode():
            changes[name] = "contents"
        elif stat.S_IMODE(path.stat().st_mode) != 0o600:
            changes[name] = "mode"
    return changes


def check_pull_dir(path):
    safe_dir(path.parent)
    if path.is_symlink():
        raise SystemExit("Refusing a symlink at the pull destination")


def run(action, host, config, *stacks, settings=None):
    """Return the base, selected files and full in-memory render for transfers."""
    if settings is None:
        settings = profile(Path(config), host)
    if action == "target":
        print(settings["deploy_host"], settings["deploy_path"], sep="\t")
        return
    # A direct transfer check can run without Make's target snapshot.
    target = os.getenv("DEPLOY_HOST"), os.getenv("DEPLOY_PATH")
    if action in ("deploy", "files") or (action == "transfer" and any(target)):
        if (settings["deploy_host"], settings["deploy_path"]) != target:
            raise SystemExit("Deployment target changed during verification")
    if action == "deploy":
        validate_storage(settings)
        return
    enabled = validate(settings)
    home = Path.home()
    destination = (
        Path(os.getenv("XDG_CONFIG_HOME") or home / ".config") / "homelab/hosts" / host
    )
    state = (
        Path(os.getenv("XDG_STATE_HOME") or home / ".local/state")
        / "homelab/hosts"
        / host
    )
    safe_dir(destination)
    if action == "transfer":
        check_pull_dir(state / "pulled")
        return state / "pulled", [], None
    safe_dir(state)
    expected = render(settings, destination, state)
    if (
        not expected
        or any(
            item["perm"] != 0o600 or name.split("/")[0] not in enabled
            for name, item in expected.items()
        )
        or not all(f"{stack}/.env" in expected for stack in enabled)
        or bool(settings.get("komodo_stacks"))
        != ("komodo/config/stacks.yaml" in expected)
    ):
        raise SystemExit("Unexpected files or permissions in the render")
    if action == "check":
        print(f"{host}: {len(expected)} private files for {', '.join(enabled)}")
        return
    changes = compare(destination, expected)
    if action in ("status", "diff"):
        for name, kind in changes.items():
            print(name if action == "status" else f"{kind:10} {name}")
        return
    if "unmanaged" in changes.values():
        raise SystemExit(
            "Unmanaged files in this profile. Review config.diff before continuing."
        )
    if action == "apply":
        for path in (destination, state):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        render(settings, destination, state, apply=True)
        changes = compare(destination, expected)
    if changes:
        raise SystemExit(
            "Profile differs. Review config.diff and run config.apply for this HOST."
        )
    if action == "files":
        files = [name for name in sorted(expected) if name.split("/")[0] in stacks]
        # Keep the complete render for rechecking after SSH, including stacks
        # outside this selection. The CLI may only print the selected names.
        return destination, files, expected


if __name__ == "__main__":
    try:
        os.umask(0o077)
        result = run(*sys.argv[1:])
        if result:
            _, files, _ = result
            for name in files:
                print(name)
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit(
            f"Profile operation failed ({type(exc).__name__}). Check paths, chezmoi and profile data."
        )
