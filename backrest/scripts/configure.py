"""Configure appdata and add the optional cloud plan from the host seed."""

import json
import os
import shlex
import subprocess
import sys
from datetime import date
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

# The workstation runs this entry point with Python's isolated mode.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from backrest_auth import curl_header
from backrest_plans import (
    AGENT_KEYS,
    APPDATA,
    CHECKOUT_MOUNTS,
    KOMODO_DUMPS,
    KOMODO_PATHS,
    PERIPHERY_KEY,
    appdata_aliases,
    check_plans,
    mount_aliases,
    overlaps,
)

CONFIG = "/data/config.json"
CLIENT = "/opt/quiesce/quiesce"
CONTROL = "/run/quiesce/control.sock"
TICKET = "/var/lib/backup-hooks/appdata.ticket"
# Match the entire first-start hook so an operator's checks survive setup.
SEED_BLOCKER = {
    "conditions": ["CONDITION_SNAPSHOT_START"],
    "onError": "ON_ERROR_FATAL",
    "actionCommand": {
        "command": "echo 'Run make backup.configure before appdata backups' >&2\nexit 1"
    },
}


def docker(args, **kwargs):
    # Run the Compose host's Docker CLI over the same SSH transport as make.
    command = [*sys.argv[1:], shlex.join(["docker", *args])]
    return subprocess.check_output(command, **kwargs)


def api(method, body):
    # Keep both the Basic header and config (including sealed fields) off argv.
    request = "data-binary = " + json.dumps(json.dumps(body)) + "\n"
    if header := curl_header():
        request += "header = " + json.dumps(header.rstrip("\n")) + "\n"
    response = docker(
        [
            "exec",
            "-i",
            "backrest",
            "curl",
            "-q",
            "--noproxy",
            "*",
            "-fsS",
            "--max-time",
            "30",
            "-H",
            "Content-Type: application/json",
            "--config",
            "-",
            "http://127.0.0.1:9898/v1.Backrest/" + method,
        ],
        input=request,
        text=True,
    )
    return json.loads(response)


def read_mounts(*names):
    lines = docker(["inspect", "-f", "{{.Name}} {{json .Mounts}}", *names], text=True)
    return {
        name.lstrip("/"): {m["Destination"]: m for m in json.loads(raw)}
        for name, raw in (line.split(" ", 1) for line in lines.splitlines())
    }


def deployment_files():
    """Return restore inputs relative to the deployed checkout, without reading secrets."""
    checkout = Path(__file__).resolve().parents[2]
    for compose in sorted(checkout.glob("*/compose.yaml")):
        stack = compose.parent.relative_to(checkout)
        for name in ("compose.yaml", ".env"):
            yield stack / name
        for script in sorted((compose.parent / "scripts").glob("*")):
            if script.is_file():
                yield script.relative_to(checkout)
    yield from map(
        PurePosixPath,
        (
            "backrest/config/config.json",
            "backrest/quiesce.yaml",
            "cloud-sync/config/rclone.conf",
            "notify/config/homelab.yml",
            "rtorrent/config/rtorrent.rc",
        ),
    )


def check_deployed_files(paths, checkout):
    # Discover optional host-specific filenames in the same read-only probe
    # that checks mandatory inputs. Never transfer their contents.
    command = r"""test -s "$1"
test -s "$2"
test -s "$3"
pgdata=${2%/*}
# Restic records a link itself, even when the probe can read its target.
if [ -L "$2" ] || [ "$(cd -P "$pgdata" && pwd -P)" != "$pgdata" ]; then
    echo 'PGDATA and PG_VERSION must be reachable without symlinks in Backrest' >&2
    exit 1
fi
for link in "$pgdata/base" "$pgdata/global" "$pgdata/global/pg_control" \
    "$pgdata/pg_xact" "$pgdata/pg_wal" "$pgdata/pg_tblspc" "$pgdata"/pg_tblspc/*; do
    if [ -L "$link" ]; then
        echo 'Linked PostgreSQL data, WAL or tablespaces are not covered by the physical snapshot' >&2
        exit 1
    fi
done
cd "$4"
for file in */compose.override.yaml */config/*.filter */config/*.yml */config/*.yaml */config/*.json; do
    [ -f "$file" ] || continue
    printf '%s\0' "$file"
done"""
    output = docker(
        [
            "exec",
            "backrest",
            "sh",
            "-ec",
            command,
            "check",
            CONFIG,
            str(paths["db"] / "PG_VERSION"),
            str(paths["passwd"] / "rutorrent.htpasswd"),
            str(checkout),
        ]
    )
    return [PurePosixPath(f) for f in output.decode().split("\0") if f]


def host_path(mounts, name, path, *, read_only=False):
    # The most specific mount wins, even if a named volume or tmpfs
    # shadows a valid parent bind. Only Backrest must be read-only.
    for parent in (path, *path.parents):
        info = mounts[name].get(str(parent))
        if not info:
            continue
        if info.get("Type", "bind") != "bind" or read_only and info["RW"]:
            return None
        return PurePosixPath(info["Source"]) / path.relative_to(parent)
    return None


def check_tree(mounts, name, target, path):
    # Compare both views at each mount boundary. A separate pg_wal bind
    # is safe only when the backup reads the same directory.
    offsets = {PurePosixPath(".")}
    for container, root in ((name, target), ("backrest", path)):
        for dest in map(PurePosixPath, mounts[container]):
            if dest.is_relative_to(root):
                offsets.add(dest.relative_to(root))
    roots = set()
    for offset in sorted(offsets):
        expected = host_path(mounts, name, target / offset)
        if (
            expected is None
            or host_path(mounts, "backrest", path / offset, read_only=True) != expected
        ):
            raise RuntimeError(
                f"Backrest mount hides {name}:{target / offset} at {path / offset}"
            )
        roots.add(expected)
    return roots


def check_sources(sources, forbidden):
    for name in sources:
        if name.anchor != "/" or ".." in name.parts:
            raise RuntimeError("Expected absolute backup paths without '..'")
        for path, label in forbidden.items():
            if overlaps(name, path):
                raise RuntimeError(f"Move {label} outside the backup sources")


def deployment_checkout(mounts):
    # Gatus can already point at the new location during a move. Only
    # Backrest's own binds or its Compose project identify this checkout.
    roots = set()
    for target, leaf in CHECKOUT_MOUNTS.items():
        source = host_path(mounts, "backrest", PurePosixPath(target))
        if source and source.parts[-2:] == ("backrest", leaf):
            roots.add(source.parents[1])
    if len(roots) > 1:
        raise RuntimeError("Backrest client and seed disagree on DEPLOY_PATH")
    if roots:
        return roots.pop()

    label = '{{index .Config.Labels "com.docker.compose.project.working_dir"}}'
    value = docker(["inspect", "-f", label, "backrest"], text=True)
    directory = PurePosixPath(value.removesuffix("\n"))
    if (
        directory.anchor != "/"
        or ".." in directory.parts
        or directory.name != "backrest"
    ):
        raise RuntimeError("Cannot verify DEPLOY_PATH from the Backrest Compose label")
    return directory.parent


def appdata_mounts(mounts):
    """Find read-only appdata binds and all aliases of excluded host directories."""
    reader = {
        dest: info
        for dest, info in mounts["backrest"].items()
        if info.get("Type", "bind") == "bind"
    }
    binds = [
        (PurePosixPath(m["Source"]), PurePosixPath(target))
        for target, m in reader.items()
        if not m["RW"] and PurePosixPath(target).is_relative_to(APPDATA)
    ]
    binds.sort(key=lambda pair: len(pair[0].parts), reverse=True)

    # Check every alias in Backrest, including extra paths added via the UI.
    # Never include the repository in its own snapshot.
    outside = {
        f"rtorrent:{target}": info
        for target, info in mounts["rtorrent"].items()
        if info.get("Type", "bind") == "bind"
        and target not in ("/data", "/passwd")
        and not target.startswith("/homelab/")
    }
    outside["REPO_DIR"] = reader.get("/repos/local")
    forbidden = mount_aliases(reader, outside)
    private = mount_aliases(
        reader,
        {
            "gatus": mounts["gatus"].get("/data"),
            "backrest": reader.get("/data"),
            "cache": reader.get("/cache"),
        },
    )
    return binds, forbidden, private


def appdata_path(binds, source):
    # The most specific host bind identifies the path to check in Backrest.
    for parent, mount in binds:
        if source.is_relative_to(parent):
            return mount / source.relative_to(parent)
    return None


def check_komodo_binds(reader):
    """Verify the two shared trees and keep live Komodo state out of Backrest."""
    for service, shared, private in (
        (
            "core",
            {"/backups": KOMODO_DUMPS, "/agent-keys": AGENT_KEYS},
            ("/config/keys",),
        ),
        ("periphery", {"/config/keys": AGENT_KEYS}, ()),
        ("mongo", {}, ("/data/db", "/data/configdb")),
    ):
        names = docker(
            [
                "ps",
                "--filter",
                "label=com.docker.compose.project=komodo",
                "--filter",
                f"label=com.docker.compose.service={service}",
                "--format",
                "{{.Names}}",
            ],
            text=True,
        ).split()
        if len(names) != 1:
            raise RuntimeError(f"Expected one running Komodo {service}")
        name = names[0]
        mounts = read_mounts(name)
        mounts["backrest"] = reader
        for target, root in shared.items():
            check_tree(mounts, name, PurePosixPath(target), root)
        for target in private:
            # Inspect live binds, including submounts that can have unrelated
            # sources. A stale Backrest override may differ from the profile.
            if mounts[name].get(target, {}).get("Type") != "bind":
                raise RuntimeError(f"Check the Komodo {service} bind at {target}")
            locations = {
                dest: info
                for dest, info in mounts[name].items()
                if PurePosixPath(dest).is_relative_to(target)
            }
            if aliases := mount_aliases(reader, locations):
                raise RuntimeError(
                    f"Backrest exposes Komodo {service}:{target} at {min(aliases)}"
                )


def komodo_sources(reader, expected):
    """Check the latest completed dump and the current key without reading secrets."""
    if not expected:
        return ()
    if set(expected.values()) != {str(KOMODO_DUMPS), str(AGENT_KEYS)}:
        raise RuntimeError("Expected both Komodo backup mounts")
    for source, target in expected.items():
        mount = reader.get(target)
        if (
            not mount
            or mount["Type"] != "bind"
            or mount["RW"]
            or PurePosixPath(mount["Source"]) != PurePosixPath(source)
        ):
            raise RuntimeError(f"Check the read-only Komodo mount at {target}")
        for dest, other in reader.items():
            if dest == target:
                continue
            if overlaps(PurePosixPath(dest), PurePosixPath(target)) or (
                other.get("Type", "bind") == "bind"
                and overlaps(PurePosixPath(source), PurePosixPath(other["Source"]))
            ):
                raise RuntimeError(f"Unexpected overlapping Komodo mount at {dest}")
    check_komodo_binds(reader)
    # A completed folder can coexist with a newer, interrupted backup.
    # Check zero-count collection names against exclusions as well.
    command = r"""
fail() { printf '%s\n' "$1" >&2; exit 1; }
require_file() {
    [ ! -L "$1" ] && [ -f "$1" ] && [ -s "$1" ] ||
        fail "Check Komodo file $1. Expected a nonempty regular file, without symlinks."
}
require_file "$2"
latest=
for dir in "$1"/????-??-??_??-??-??; do
    [ ! -L "$dir" ] || fail "Check symlinked Komodo dump directory $dir"
    if [ -L "$dir/COMPLETE" ] || [ -e "$dir/COMPLETE" ]; then latest=$dir; fi
done
[ -n "$latest" ] || fail 'Run Backup Core Database before enabling Komodo snapshots'
marker="$latest/COMPLETE"
require_file "$marker"
printf '%s\0' "$marker"
invalid_marker() { fail "Check the collection list in $marker"; }
seen=" "
while read -r name count extra || [ -n "$name" ]; do
    [ -n "$name" ] || continue
    case "$name" in *[!A-Za-z0-9_]*) invalid_marker ;; esac
    case "$count" in ''|*[!0-9]*) invalid_marker ;; esac
    [ -z "$extra" ] || invalid_marker
    case "$seen" in *" $name "*) invalid_marker ;; esac
    seen="$seen$name "
    f="$latest/$name.gz"
    if [ "$name" = Stats ]; then f="$1/Stats.gz"; fi
    if [ "$name" = Server ] && [ "$count" = 0 ]; then invalid_marker; fi
    if [ "$count" != 0 ]; then require_file "$f"; fi
    printf '%s\0' "$f"
done < "$marker"
case "$seen" in *" Server "*) ;; *) fail "Missing Server collection in $marker" ;; esac
for f in "$latest"/*.gz; do
    require_file "$f"
    printf '%s\0' "$f"
done
if [ -L "$1/Stats.gz" ] || [ -e "$1/Stats.gz" ]; then require_file "$1/Stats.gz"; fi
"""
    files = docker(
        [
            "exec",
            "backrest",
            "sh",
            "-ec",
            command,
            "check",
            str(KOMODO_DUMPS),
            str(PERIPHERY_KEY),
        ]
    )
    required = {PurePosixPath(f) for f in files.decode().split("\0") if f}
    required.add(KOMODO_DUMPS / "Stats.gz")
    return (*KOMODO_PATHS, *sorted(required))


def deployment_paths(mounts, binds, paths, deploy_path, check_files):
    # Docker selects containers by name, independently of Make's destination.
    # Compare host paths before translating the checkout into Backrest's view.
    checkout = deployment_checkout(mounts)
    if deploy_path is not None:
        expected = PurePosixPath(deploy_path)
        if expected.anchor == "//":  # Linux treats two leading slashes as one.
            expected = PurePosixPath("/", *expected.parts[1:])
        if checkout != expected:
            raise RuntimeError("Running checkout does not match DEPLOY_PATH")
    root = appdata_path(binds, checkout)
    if root is None:
        raise RuntimeError(f"Mount the deployed checkout read-only below {APPDATA}")
    files = list(deployment_files())
    if check_files:
        files.extend(check_files(paths, root))
    for file in files:
        if (
            host_path(mounts, "backrest", root / file, read_only=True)
            != checkout / file
        ):
            raise RuntimeError(f"Backrest mount hides deployed {root / file}")
    return tuple(root / file for file in files)


def sources(mounts, pgdata, *, deploy_path=None, check_files=None, komodo=None):
    """Translate Docker bind sources to the paths restic sees, including nested mounts."""
    binds, forbidden, private = appdata_mounts(mounts)

    def resolve(name, target):
        target = PurePosixPath(target)
        source = host_path(mounts, name, target)
        if source is None:
            raise RuntimeError(f"{name}:{target} must use a bind mount")
        path = appdata_path(binds, source)
        if path is None:
            raise RuntimeError(
                f"Mount {name}:{target} read-only below {APPDATA} in Backrest"
            )
        if path == APPDATA:
            raise RuntimeError(f"{name} must use its own data directory")
        check_tree(mounts, name, target, path)
        return path

    # PostgreSQL 18+ puts PGDATA below the bind (e.g. 19/docker). Locate
    # the active cluster, including hosts still using the older layout.
    cluster = PurePosixPath(pgdata)
    if not cluster.is_absolute() or ".." in cluster.parts:
        raise RuntimeError("Expected an absolute PGDATA path")
    if host_path(mounts, "miniflux-db", cluster) is None:
        raise RuntimeError("PGDATA must be inside a PostgreSQL bind mount")
    paths = {
        "appdata": appdata_aliases(mounts["backrest"]),
        "komodo": komodo_sources(mounts["backrest"], komodo),
        "forbidden": forbidden,
        "db": resolve("miniflux-db", cluster),
        "dumps": resolve("miniflux-db-dump", "/dumps"),
        "data": resolve("rtorrent", "/data"),
        "passwd": resolve("rtorrent", "/passwd"),
        "beszel": resolve("beszel", "/beszel_data"),
        "config": resolve("gatus", "/config"),
        "private": private,
    }
    paths["deployment"] = deployment_paths(
        mounts, binds, paths, deploy_path, check_files
    )
    for excluded, key in private.items():
        if excluded.is_relative_to(APPDATA) and any(
            path.is_relative_to(excluded) for path in required_paths(paths)
        ):
            raise RuntimeError(f"{key} must use a separate data directory")
    return paths


def database_trees(db):
    # Unanchored rules such as pg_xact/* never mention the cluster root.
    # Check every standard top-level directory without scanning live files.
    directories = (
        "base global pg_commit_ts pg_dynshmem pg_logical pg_multixact "
        "pg_notify pg_replslot pg_serial pg_snapshots pg_stat pg_stat_tmp "
        "pg_subtrans pg_tblspc pg_twophase pg_wal pg_xact"
    )
    return (db, *(db / name for name in directories.split()))


def required_paths(paths):
    """Check roots and representative files against name-only glob rules."""
    session = paths["data"] / "rtorrent/.session"
    torrent = "A" * 40 + ".torrent"
    return (
        PurePosixPath(CONFIG),
        *paths["komodo"],
        paths["config"] / "config.yaml",
        *paths["deployment"],
        *database_trees(paths["db"]),
        paths["db"] / "PG_VERSION",
        paths["db"] / "postgresql.conf",
        paths["db"] / "postgresql.auto.conf",
        paths["db"] / "pg_hba.conf",
        paths["db"] / "pg_ident.conf",
        paths["db"] / "global/pg_control",
        paths["dumps"] / f"miniflux-{date.today().isoformat()}.dump",
        session,
        session / torrent,
        session / (torrent + ".rtorrent"),
        session / (torrent + ".libtorrent_resume"),
        paths["passwd"] / "rutorrent.htpasswd",
        paths["beszel"] / "data.db",
        paths["beszel"] / "auxiliary.db",
        paths["beszel"] / "agent",
    )


def flag_words(flag, plan):
    # Backrest's google/shlex starts comments only at a word boundary.
    # Python's comments=True would also strip the suffix from name#1.
    lexer = shlex.shlex(flag, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    stream = lexer.instream
    while char := stream.read(1):
        if char in lexer.whitespace:
            continue
        if char == "#":
            stream.readline()
            continue
        stream.seek(stream.tell() - 1)
        try:
            word = lexer.get_token()
        except ValueError:
            raise RuntimeError(f"Review {plan} flag quoting") from None
        # google/shlex removes escapes inside double quotes more broadly
        # than Python does. Never let a literal backslash hide an option.
        if "\\" in word:
            raise RuntimeError(f"Review {plan} flags with backslash escapes")
        yield word


# restic backup options whose next argument is data even if it starts with
# a dash. Exclusion options are checked separately below. Keep these aligned
# with "restic backup --help" when updating Backrest.
VALUE_OPTIONS = frozenset(
    """
    -g --group-by -H --host --hostname --parent --tag --time --read-concurrency
    --stdin-filename
    --cacert --cache-dir --compression --http-user-agent --key-hint
    --limit-download --limit-upload -o --option --pack-size --password-command
    -p --password-file -r --repo --repository-file --retry-lock
    --stuck-request-timeout --tls-client-cert
    """.split()
)
EXTERNAL_EXCLUSIONS = {
    "--exclude-file",
    "--iexclude-file",
    "--exclude-if-present",
    "--exclude-larger-than",
}


def flag_exclusions(flags, plan="appdata"):
    # Backrest splits each entry separately before passing all args to restic.
    if not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
        raise RuntimeError(f"Review {plan} flags. Expected a list of strings")
    args = (arg for flag in flags for arg in flag_words(flag, plan))
    appdata = plan == "appdata"
    values = VALUE_OPTIONS
    if not appdata:
        # Other plans may use their own exclusions and filesystem policy.
        values |= EXTERNAL_EXCLUSIONS | {"-e", "--exclude", "--iexclude"}
    for token in args:
        # restic groups short switches. Skip only switches that take no
        # following value, so -vepg16 is an exclusion but -Hexample is a host.
        arg = token
        if token.startswith("-") and not token.startswith("--"):
            arg = "-" + token[1:].lstrip("fqv" if appdata else "fqvxnh")
        option, sep, value = arg.partition("=")
        disabled = value.lower() in ("0", "false", "f")
        if (
            not token.startswith("-")
            or token in ("-", "--")
            or option.startswith("--files-from")
            or (option in ("--stdin", "--stdin-from-command") and not disabled)
        ):
            raise RuntimeError(
                f"Review {plan} flags. Supply backup sources in paths only"
            )
        if not sep and option in values:
            # pflag consumes the next word even if it looks like a switch.
            if next(args, None) is None:
                raise RuntimeError(f"Missing {plan} flag value for {option}")
            continue
        if not appdata:
            continue
        if arg.startswith("-h") or option == "--help":
            if option in ("-h", "--help") and disabled:
                continue
            raise RuntimeError("Remove --help (-h) from persistent appdata flags")
        if arg.startswith("-n") or option == "--dry-run":
            # In -nf=false only -f is false. The earlier -n is still active.
            if option in ("-n", "--dry-run") and disabled:
                continue
            raise RuntimeError(
                "Remove --dry-run (-n) from persistent appdata flags. "
                "A successful dry run does not write a snapshot"
            )
        if arg.startswith("-x") or option == "--one-file-system":
            if option in ("-x", "--one-file-system") and disabled:
                continue
            raise RuntimeError(
                f"Review appdata exclusions manually for {option}. "
                "A nested dump mount can be on a different filesystem"
            )
        if option in EXTERNAL_EXCLUSIONS:
            raise RuntimeError(f"Review appdata exclusions manually for {option}")
        if arg.startswith("-e") and len(arg) > 2:
            yield arg[2:].removeprefix("="), False
        elif option in ("--exclude", "--iexclude", "-e"):
            if not sep:
                value = next(args, None)
                if value and value.startswith("-"):
                    # The apparent exclusion could itself be another flag's
                    # value. Require an unambiguous inline pattern.
                    raise RuntimeError(
                        f"Review appdata flags. Use {option}=PATTERN for a leading dash"
                    )
            if not value:
                raise RuntimeError(f"Missing appdata exclusion pattern for {option}")
            yield value, option == "--iexclude"


def check_plan_flags(config, plan):
    """Reject hidden sources for any plan and collect appdata exclusions."""
    rules = list(flag_exclusions(plan.get("backup_flags", []), plan["id"]))
    for repo in config.get("repos", []):
        if repo["id"] == plan.get("repo"):
            rules.extend(flag_exclusions(repo.get("flags", []), plan["id"]))
    return rules


def excluded_by(path, pattern, *, protect_tree=False, ignore_case=False):
    """Check a restic path or ancestor. Only ** spans multiple components."""
    # Reject syntax whose Go filepath.Match semantics differ from fnmatch.
    if "\\" in pattern or "[!" in pattern or ".." in pattern.split("/"):
        raise RuntimeError(f"Review unsupported appdata exclusion {pattern!r}")
    if ignore_case:
        path = PurePosixPath(str(path).lower())
        pattern = pattern.lower()
    parts = path.parts[1:]
    rule = PurePosixPath(pattern)
    if not rule.parts:
        return False
    anchored = rule.is_absolute()
    positions = {0} if anchored else set(range(len(parts)))
    for part in rule.parts[int(anchored) :]:
        if not positions:
            return False
        if part == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            glob = part.replace("[^", "[!")
            positions = {
                i + 1
                for i in positions
                if i < len(parts) and fnmatchcase(parts[i], glob)
            }
            # A rule rooted inside a physical cluster or a session can
            # invalidate the whole restore, regardless of today's filenames.
            if protect_tree and len(parts) in positions:
                return True
    return bool(positions)


def enable_warning_alerts(config, seed):
    """Extend matching failure hooks in place. Backrest only reads the seed once."""
    warning = "CONDITION_SNAPSHOT_WARNING"
    error = "CONDITION_SNAPSHOT_ERROR"
    templates = {(p.get("repo"), p["id"]): p for p in seed["plans"]}
    repositories = {r["id"]: r for r in config["repos"]}
    for plan in config["plans"]:
        template = templates.get((plan.get("repo"), plan["id"]))
        if not template:
            continue
        hooks = plan.get("hooks", [])
        inherited = repositories.get(plan.get("repo"), {}).get("hooks", [])
        for target in template.get("hooks", []):
            if target.get("onError") != "ON_ERROR_IGNORE":
                continue
            events = target.get("conditions", [])
            url = target.get("actionShoutrrr", {}).get("shoutrrrUrl", "")
            command = target.get("actionCommand", {}).get("command", "")
            if events == [error, "CONDITION_ANY_ERROR", warning] and url.startswith(
                "generic+http://notify:8000/notify/homelab?"
            ):
                action = "actionShoutrrr"
            elif (
                events == [error, warning]
                and "http://gatus:8080/api/v1/endpoints/backrest_" in command
                and "/external?success=false" in command
            ):
                action = "actionCommand"
            else:
                continue
            # Respect existing warning handlers, including repository-wide ones.
            if any(
                action in h and warning in h.get("conditions", [])
                for h in hooks + inherited
            ):
                continue
            # GetConfig omits the default ON_ERROR_IGNORE. Never copy a token,
            # command or destination from the seed over an operator's changes.
            previous = target | {"conditions": events[:-1]}
            matches = [
                hook
                for hook in hooks
                if {"onError": "ON_ERROR_IGNORE"} | hook == previous
            ]
            if len(matches) == 1:
                matches[0]["conditions"].append(warning)


def add_cloud(config, seed):
    # A fresh host already has the seed plan when this script first runs.
    # Verify both sides of the mirror on later runs as well.
    active = next((p for p in config["plans"] if p["id"] == "cloud"), None)
    cloud = active or next((p for p in seed["plans"] if p["id"] == "cloud"), None)
    if cloud is None:
        return
    pairs = {"/userdata/cloud": "/data", "/userdata/cloud-history": "/history"}
    paths = {str(PurePosixPath(path)) for path in cloud["paths"]}
    if active and paths.isdisjoint(pairs):
        return  # An unrelated, operator-defined cloud plan.
    if not pairs.keys() <= paths or cloud["repo"] not in {
        r["id"] for r in config["repos"]
    }:
        raise RuntimeError("Unexpected cloud backup paths or repository")
    if not active and paths != pairs.keys():
        raise RuntimeError("Unexpected cloud backup paths in seed")
    mounts = read_mounts("backrest", "cloud-sync")
    # A missing cloud plan may be imported from the seed after live plan
    # validation. Its mounts must not expose appdata under another name.
    check_plans([cloud], appdata_aliases(mounts["backrest"]))
    check_plan_flags(config, cloud)
    repo = mounts["backrest"].get("/repos/local")
    forbidden = mount_aliases(mounts["backrest"], {"REPO_DIR": repo})
    check_sources(map(PurePosixPath, paths), forbidden)
    roots = set()
    for dest, target in pairs.items():
        current = check_tree(
            mounts, "cloud-sync", PurePosixPath(target), PurePosixPath(dest)
        )
        if any(overlaps(path, other) for path in current for other in roots):
            raise RuntimeError("Keep cloud mirrors and history separate")
        roots.update(current)
    if not active:
        config["plans"].append(cloud)


# Only replace the exact hook installed by earlier versions. A custom end
# command may contain operator checks and must still block automatic migration.
PREVIOUS_END_COMMAND = (
    f"{CLIENT} end appdata --ticket {TICKET}"
    + """ || {
  curl -fsS --max-time 10 --data-urlencode 'tag=primary' \\
    --data-urlencode 'title=Backrest appdata recovery failed' \\
    --data-urlencode 'body=Check Quiesce status and container health before another backup.' \\
    http://notify:8000/notify/homelab >/dev/null
  exit 1
}"""
)


def quiesce_hook(action, condition):
    command = f"{CLIENT} {action} appdata --ticket {TICKET}"
    if action == "end":
        # A fatal END stops the success heartbeat. The snapshot can already
        # exist, so notify directly even if Backrest runs no further hooks.
        # Exit 3 acknowledges recovery and ticket cleanup with a warning.
        command += r""" || {
  result=$?
  if [ "$result" -eq 3 ]; then
    title='Backrest appdata snapshot may be inconsistent'
    body='Services resumed. Check the Quiesce warning and run a new appdata backup.'
  else
    title='Backrest appdata recovery failed'
    body='Check Quiesce status and container health before another backup.'
  fi
  curl -fsS --max-time 10 --data-urlencode 'tag=primary' \
    --data-urlencode "title=$title" \
    --data-urlencode "body=$body" \
    http://notify:8000/notify/homelab >/dev/null || true
  exit "$result"
}"""
    return {
        "conditions": [condition],
        "onError": "ON_ERROR_FATAL",
        "actionCommand": {"command": command},
    }


def check_live_plan(plan):
    # The daemon loads its plan at startup. A new YAML file on the host
    # does not prove which containers the next snapshot will actually stop.
    required = {
        "beszel",
        "beszel-agent",
        "rtorrent",
        "miniflux",
        "miniflux-db-dump",
        "miniflux-db",
    }

    def wave(row, field):
        value = row[field]
        if type(value) is not int or value < 1:
            raise ValueError
        return value

    try:
        owner = plan["hook_owner"]
        if owner["name"] != "backrest" or owner["state"] != "running":
            raise ValueError
        rows = plan["rows"]
        by_container = {row["container"]: row for row in rows}
        if len(by_container) != len(rows) or not required <= by_container.keys():
            raise ValueError
        database = by_container["miniflux-db"]
        if database["ready"] != "healthy":
            raise ValueError
        for client in ("miniflux", "miniflux-db-dump"):
            consumer = by_container[client]
            if wave(consumer, "stop_wave") >= wave(database, "stop_wave") or wave(
                consumer, "start_wave"
            ) <= wave(database, "start_wave"):
                raise ValueError
    except KeyError, TypeError, ValueError:
        raise RuntimeError(
            "Check the live Quiesce appdata plan, Backrest hook owner and PostgreSQL order"
        ) from None


def check_quiesce():
    client = ["exec", "backrest", CLIENT]
    status = json.loads(docker([*client, "status", "--socket", CONTROL, "--json"]))
    if status.get("phase") != "idle":
        raise RuntimeError("Quiesce is busy, check its status before reconfiguring")
    docker(
        [
            "exec",
            "backrest",
            "sh",
            "-ec",
            'test -w "${1%/*}" && test ! -e "$1" && test ! -L "$1"',
            "check",
            TICKET,
        ]
    )
    preview = docker(
        [
            "exec",
            "backrest",
            "curl",
            "-q",
            "--noproxy",
            "*",
            "-fsS",
            "--max-time",
            "10",
            "--unix-socket",
            CONTROL,
            "http://localhost/v1/plans/appdata",
        ]
    )
    check_live_plan(json.loads(preview))


def controls_services(hook):
    command = hook.get("actionCommand", {}).get("command", "")
    return (
        "/run/backup-control/" in command or CLIENT in command or "actionDocker" in hook
    )


def check_repository_hooks(config, plan):
    # Backrest runs repository hooks before plan hooks. The snapshot result
    # and END are dispatched together, so either can skip the plan's end.
    completion = {
        "CONDITION_ANY_ERROR",
        "CONDITION_SNAPSHOT_END",
        "CONDITION_SNAPSHOT_ERROR",
        "CONDITION_SNAPSHOT_SKIPPED",
        "CONDITION_SNAPSHOT_SUCCESS",
        "CONDITION_SNAPSHOT_WARNING",
    }
    for repo in config.get("repos", []):
        if repo["id"] != plan["repo"]:
            continue
        for hook in repo.get("hooks", []):
            # A second begin can acquire the ticket before the plan does.
            # Backrest can then skip END when the plan's own begin fails.
            if controls_services(hook):
                raise RuntimeError("Review conflicting repository control hooks")
            if hook.get("onError", "ON_ERROR_IGNORE") == "ON_ERROR_IGNORE":
                continue
            if completion.intersection(hook.get("conditions", [])):
                raise RuntimeError(
                    "A repository hook can prevent Quiesce end. Move it after "
                    "end in the appdata plan or use ON_ERROR_IGNORE"
                )


def runtime_exclusions(sources, paths):
    check_sources(sources, paths["forbidden"])
    private = {
        PurePosixPath(p): "Backrest or Quiesce runtime data"
        for p in ("/data", "/cache", "/var/lib/backup-hooks", "/run/quiesce")
    }
    # A host directory can appear under multiple bind mounts. Exclude every
    # copy reachable from this plan, preserving the explicit active config.
    sources = sources - {PurePosixPath(CONFIG)}
    check_sources(sources, private)
    hidden = set()
    for path in paths["private"]:
        for source in sources:
            if source.is_relative_to(path):
                raise RuntimeError("Keep runtime directories outside backup sources")
            if path.is_relative_to(source):
                hidden.add(path)
    return hidden


LEGACY_EXCLUDES = {
    f"{APPDATA}/{pattern}"
    for pattern in (
        "rtorrent",
        "miniflux/db",
        "miniflux/dumps/.base-*",
        "homelab-ready/.work-*",
        "homelab-ready/.lock",
        "homelab-ready/.previous",
        "beszel/data.db*",
        "beszel/auxiliary.db*",
        "gatus/data/data.db*",
    )
}


def appdata_exclusions(plan, hidden, dumps, lock, migrated):
    # Once migrated, an operator may have added an identical pattern by hand.
    old = set() if migrated else LEGACY_EXCLUDES
    excludes = [path for path in plan.get("excludes", []) if path not in old]
    for path in (*sorted(hidden), dumps / ".miniflux.dump.tmp", lock):
        # These are literal paths but restic treats each exclusion as a glob.
        pattern = str(path)
        if any(char in pattern for char in "*?[]\\"):
            raise RuntimeError(
                f"Glob character in generated appdata exclusion {pattern!r}"
            )
        if pattern not in excludes:
            excludes.append(pattern)
    return excludes


def check_appdata_exclusions(config, plan, paths, excludes, lock):
    rules = [(pattern, False) for pattern in excludes]
    rules.extend((pattern, True) for pattern in plan.get("iexcludes", []))
    rules.extend(check_plan_flags(config, plan))
    session = lock.parent
    protected = (*database_trees(paths["db"]), session, KOMODO_DUMPS)
    for path in required_paths(paths):
        for pattern, ignore_case in rules:
            if path == session and (
                pattern == str(lock)
                or ignore_case
                and pattern.lower() == str(lock).lower()
            ):
                continue
            if excluded_by(
                path, pattern, protect_tree=path in protected, ignore_case=ignore_case
            ):
                raise RuntimeError(
                    f"Appdata exclusion {pattern!r} hides {path}. Review the active plan"
                )


def appdata_hooks(hooks, migrated):
    begin = quiesce_hook("begin", "CONDITION_SNAPSHOT_START")
    end = quiesce_hook("end", "CONDITION_SNAPSHOT_END")
    previous_end = {**end, "actionCommand": {"command": PREVIOUS_END_COMMAND}}
    legacy = "curl -fsS --max-time 1200 --unix-socket /run/backup-control/control.sock -X POST http://localhost/"
    others = []
    for hook in hooks:
        command = hook.get("actionCommand", {}).get("command", "")
        if hook in (begin, end, previous_end, SEED_BLOCKER) or command in (
            legacy + "stop",
            legacy + "start",
        ):
            continue
        if (
            not migrated
            and command == f"find {APPDATA}/homelab-ready/current/.complete -type f"
        ):
            continue
        if controls_services(hook):
            raise RuntimeError(
                "Review conflicting appdata control hooks before migrating"
            )
        others.append(hook)
    # START can fail without END. Acquire last, release first, never on a bare ERROR.
    return [end, *others, begin]


def check_admin(config):
    # A running instance ignores the seed. Basic credentials alone prove
    # nothing when Backrest has disabled authentication.
    auth = config.get("auth") or {}
    if auth.get("disabled") or not any(
        user.get("name") == "admin" for user in auth.get("users", [])
    ):
        raise RuntimeError("Enable the Backrest admin login before configuring backups")


def configure(config, paths):
    plan = check_plans(config.get("plans"), paths["appdata"])
    if plan is None:
        raise RuntimeError("Create the appdata plan before configuring Quiesce")
    for other in config["plans"]:
        if other is not plan:
            check_plan_flags(config, other)
    check_repository_hooks(config, plan)
    if plan.get("docker"):
        raise RuntimeError(
            "Use a paths plan for Quiesce, without Backrest Docker actions"
        )
    sources = {PurePosixPath(path) for path in plan["paths"]}
    if not paths["komodo"]:
        # A parent like /userdata is valid without the generated mounts.
        # A leftover mount would still pull its contents into that parent.
        for root in (KOMODO_DUMPS, AGENT_KEYS):
            mounted = root in paths["appdata"]
            if any(
                path.is_relative_to(root) or (mounted and root.is_relative_to(path))
                for path in sources
            ):
                raise RuntimeError("Review stale Komodo paths in the appdata plan")
    extra = [path for path in KOMODO_PATHS if paths["komodo"] and path not in sources]
    sources.update(extra)
    hidden = runtime_exclusions(sources, paths)
    # Remove just the old preparation job's exclusions and freshness hook.
    hooks = plan.get("hooks", [])
    migrated = any(
        CLIENT in hook.get("actionCommand", {}).get("command", "") for hook in hooks
    )
    lock = paths["data"] / "rtorrent/.session/rtorrent.lock"
    excludes = appdata_exclusions(plan, hidden, paths["dumps"], lock, migrated)
    check_appdata_exclusions(config, plan, paths, excludes, lock)
    hooks = appdata_hooks(hooks, migrated)

    # Leave the active plan untouched until all checks have passed.
    plan["paths"].extend(map(str, extra))
    if PurePosixPath(CONFIG) not in sources:
        plan["paths"].append(CONFIG)
    plan["excludes"] = excludes
    plan["hooks"] = hooks


def main():
    if not sys.argv[1:] or not os.environ.get("DEPLOY_PATH"):
        raise SystemExit("Run make backup.configure from the repository root")
    check_quiesce()
    pgdata = docker(["exec", "miniflux-db", "printenv", "PGDATA"], text=True).strip()
    mounts = read_mounts(
        "backrest", "miniflux-db", "miniflux-db-dump", "rtorrent", "beszel", "gatus"
    )
    paths = sources(
        mounts,
        pgdata,
        deploy_path=os.environ["DEPLOY_PATH"],
        check_files=check_deployed_files,
        komodo=json.loads(os.environ.get("KOMODO_BACKUP_MOUNTS", "{}")),
    )
    config = api("GetConfig", {})
    if os.environ.get("BACKREST_ADMIN_ENTRY") or paths["komodo"]:
        check_admin(config)
    before = json.dumps(config, sort_keys=True)
    configure(config, paths)
    seed = json.loads(docker(["exec", "backrest", "cat", "/seed/config.json"]))
    add_cloud(config, seed)
    enable_warning_alerts(config, seed)
    if json.dumps(config, sort_keys=True) != before:
        api("SetConfig", config)
        print("Updated Backrest plans")
    else:
        print("Backrest already configured")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as err:
        # SSH and the file probes already wrote their diagnostic to stderr.
        # Avoid dumping the entire remote command in a Python traceback.
        raise SystemExit(err.returncode) from None
    except RuntimeError as err:
        raise SystemExit(str(err)) from None
