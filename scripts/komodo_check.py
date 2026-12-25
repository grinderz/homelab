"""Verify Periphery sees exactly the selected projects before registering them."""

import json
import re
import shlex
import sys
from pathlib import PurePosixPath

LABELS = '{{index .Config.Labels "com.docker.compose.service"}} {{index .Config.Labels "com.docker.compose.config-hash"}}'
IMAGE_FILES = '{{index .Config.Labels "com.docker.compose.service"}} {{index .Config.Labels "com.docker.compose.project.config_files"}} {{.Config.Image}}'
IMAGE_SCRIPT = "scripts/komodo-image.sh"
# Every managed appdata target needs an idle check before deployment.
# "mute" silences all stack state changes, including planned stops.
# "alert" keeps them enabled. Both modes retain health alerts.
QUIESCE_GUARD = {"beszel": "mute", "miniflux": "mute", "rtorrent": "mute"}
IMAGES = {
    "gatus": {"gatus": ("twinproduction/gatus", "v")},
    "notify": {"notify": ("caronc/apprise", "")},
    "cloud-sync": {"cloud-sync": ("rclone/rclone", "")},
    "beszel": {
        "beszel": ("henrygd/beszel", ""),
        "beszel-agent": ("henrygd/beszel-agent", ""),
    },
    "miniflux": {
        "miniflux": ("miniflux/miniflux", ""),
        "db": ("postgres", ""),
        "db-dump": ("postgres", ""),
    },
    "rtorrent": {"rtorrent": ("crazymax/rtorrent-rutorrent", "")},
}


def compose_files(name):
    files = ["compose.yaml"]
    if name in ("beszel", "backrest"):
        files.append("compose.override.yaml")
    return files


def check_mounts(data, root, names):
    expected = {f"{root}/{name}": False for name in names}
    if "backrest" in names:
        expected[f"{root}/backrest/bin"] = True
    directory = PurePosixPath(root)
    error = "Check Periphery project mounts and read-only flags"
    try:
        for mount in json.loads(data):
            source, target = mount["Source"], mount["Destination"]
            # Also reject aliases exposing a project elsewhere, and binds
            # of the whole checkout or a parent directory.
            if not any(
                path.is_relative_to(directory) or directory.is_relative_to(path)
                for path in map(PurePosixPath, (source, target))
            ):
                continue
            if (
                mount["Type"] != "bind"
                or source != target
                or target not in expected
                or mount["RW"] is not expected.pop(target)
            ):
                raise SystemExit(error)
    except ValueError, KeyError, TypeError:
        raise SystemExit(error) from None
    if expected:
        raise SystemExit(error)


def service_hashes(rows):
    hashes = {}
    for row in rows.splitlines():
        service, digest = row.split()
        if service in hashes or not re.fullmatch(rb"[0-9a-f]{64}", digest):
            raise ValueError
        hashes[service] = digest
    return hashes


def image_version(name, service, image):
    expected, prefix = IMAGES[name][service]
    repo, _, tag = image.partition(":")
    number = r"(0|[1-9][0-9]*)"
    suffix = "-alpine" if expected == "postgres" else rf"\.{number}"
    if name == "rtorrent":
        suffix += rf"-(0)\.{number}\.{number}"
    version = re.fullmatch(rf"{prefix}{number}\.{number}{suffix}", tag)
    if repo != expected or len(tag) > 128 or not version:
        raise ValueError
    return tuple(map(int, version.groups()))


def base_images(capture, directory, name, flags):
    images = {}
    for service in IMAGES[name]:
        selector = f" {service}" if len(IMAGES[name]) > 1 else ""
        output = capture(
            f"cd {shlex.quote(directory)} && "
            f"docker compose -p {name} {flags} --env-file .env config --images{selector}"
        )
        images[service] = output.decode("ascii").splitlines()
    if name == "miniflux":
        # Compose also lists the db dependency of each consumer, in either
        # order. Remove exactly one occurrence, even for the same dump image.
        (database,) = images["db"]
        for service in ("miniflux", "db-dump"):
            images[service].remove(database)
    return {service: image for service, (image,) in images.items()}


def image_override(capture, root, name, flags):
    # Compose records stdin as "-" without preserving the submitted YAML.
    # Reconstruct only the allowed image change. Any other change must still
    # fail the comparison with the running service's configuration hash.
    directory = f"{root}/{name}"
    paths = ",".join(f"{directory}/{file}" for file in compose_files(name))
    result = capture(f"""set -eu
cd {shlex.quote(directory)}
ids=$(docker ps -q --no-trunc --filter label=com.docker.compose.project={name})
test -n "$ids"
docker inspect --format {shlex.quote(IMAGE_FILES)} $ids""")
    try:
        live = {}
        for row in result.decode("ascii").splitlines():
            service, files, image = row.split(" ")
            if service in live or files not in (paths, paths + ",-"):
                raise ValueError
            live[service] = (files != paths, image)
        if live.keys() != IMAGES[name].keys():
            raise ValueError
        if name not in ("miniflux", "rtorrent") and not any(
            stdin for stdin, _ in live.values()
        ):
            return None

        base = base_images(capture, directory, name, flags)
        if name == "miniflux" and (
            base["db"] != base["db-dump"] or live["db"][1] != live["db-dump"][1]
        ):
            raise ValueError

        # Compose may have recreated just one service. An untouched container
        # must still use its own base image, even if a sibling was upgraded.
        changes = {}
        for service in IMAGES[name]:
            stdin, image = live[service]
            current = image_version(name, service, image)
            original = image_version(name, service, base[service])
            if name == "rtorrent":
                # A newer ruTorrent must not hide an older rTorrent, or vice versa.
                if current[:3] < original[:3] or current[3:] < original[3:]:
                    raise ValueError
            elif current < original:
                raise ValueError
            if name == "miniflux" and service == "db" and current[0] != original[0]:
                raise ValueError
            if stdin:
                changes[service] = {"image": image}
            elif image != base[service]:
                raise ValueError
    except ValueError:
        raise SystemExit(
            f"Check {name} Compose files and stable image versions"
        ) from None
    # A GitHub-only upgrade survives ordinary restarts, but a fresh
    # Compose up from the files on disk can revert it. Warn before the
    # preview, which can itself fail if GitHub is unavailable.
    for service, override in changes.items():
        if override["image"] != base[service]:
            print(
                f"Warning: {name}/{service} runs {override['image']}. "
                f"Host autostart can revert it to {base[service]}. "
                f"Review deploy.diff for STACK={name} and reconcile the deployed tag.",
                file=sys.stderr,
            )
    if changes:
        return json.dumps({"services": changes}, separators=(",", ":"))
    return None


def check_projects(capture, root, names, periphery_id, image_sources=None):
    mounts = capture("docker inspect --format '{{json .Mounts}}' " + periphery_id)
    check_mounts(mounts, root, names)
    for name in names:
        files = compose_files(name)
        flags = shlex.join(arg for file in files for arg in ("-f", file))
        override = files[1] if len(files) > 1 else ""
        # Compare default file discovery on the host with Komodo's explicit
        # flags in Periphery, including the two different process environments.
        host_cmd = "docker compose"
        agent_cmd = f'docker exec -w "$PWD" {periphery_id} docker compose -p {name} {flags} --env-file .env'
        selected = name in IMAGES and (image_sources or {}).get(name)
        if selected and (model := image_override(capture, root, name, flags)):
            feed = f"printf '%s\\n' {shlex.quote(model)} | "
            compose = f"docker compose -p {name} {flags} -f - --env-file .env"
            host_cmd = feed + compose
            agent_cmd = f'{feed}docker exec -i -w "$PWD" {periphery_id} {compose}'
        command = f"""set -eu
cd {shlex.quote(f"{root}/{name}")}
override={shlex.quote(override)}
if [ -n "$override" ] && [ ! -f "$override" ]; then exit 1; fi
for file in compose.override.* docker-compose.override.*; do
    [ -e "$file" ] || [ -L "$file" ] || continue
    [ "$file" = "$override" ] && [ ! -L "$file" ] || exit 1
done
{host_cmd} config --hash '*'
echo --
{agent_cmd} config --hash '*'
echo --
ids=$(docker ps -q --no-trunc --filter label=com.docker.compose.project={name})
test -n "$ids"
docker inspect --format {shlex.quote(LABELS)} $ids"""
        error = f"Compose configuration differs on the host, Periphery or running {name} services"
        try:
            host, agent, live = map(service_hashes, capture(command).split(b"--\n"))
        except ValueError:
            raise SystemExit(error) from None
        if selected and host.keys() != {service.encode() for service in IMAGES[name]}:
            raise SystemExit(error)
        if not host or host != agent or host != live:
            raise SystemExit(error)
