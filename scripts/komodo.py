"""Adopt existing Compose projects. Configure image selection for opted-in stacks."""

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from functools import partial
from pathlib import Path

from komodo_check import (
    IMAGE_SCRIPT,
    IMAGES,
    QUIESCE_GUARD,
    check_projects,
    compose_files,
)
from remote import KOMODO


def check(ok, message):
    if not ok:
        raise SystemExit(message)


def capture(remote, command, body=b""):
    """Keep passwords, headers, Docker metadata and error bodies off the terminal."""
    try:
        result = subprocess.run(
            [*remote.ssh, remote.host, command],
            input=body,
            capture_output=True,
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit("SSH timeout. Check komodo.plan before retrying.") from None
    check(
        result.returncode == 0,
        "Komodo SSH check failed. Verify the deployment and Core login.",
    )
    return result.stdout


class Core:
    def __init__(self, remote, container, environment):
        self.remote = remote
        self.container = container
        self.token = None
        # The managed template quotes every value and doubles literal dollars.
        values = {}
        for line in environment.splitlines():
            key, _, value = line.partition("=")
            if key in {"ADMIN_USERNAME", "ADMIN_PASSWORD", "SERVER_NAME"}:
                values[key] = json.loads(value).replace("$$", "$")
        self.server = values.get("SERVER_NAME") or "Local"
        login = self.call(
            "LoginLocalUser",
            username=values.get("ADMIN_USERNAME") or "admin",
            password=values["ADMIN_PASSWORD"],
        )
        check(
            login.get("type") == "Jwt",
            "Check the Komodo local login and authentication method",
        )
        self.token = login["data"]["jwt"]
        check(self.token, "Komodo login failed")

    def call(self, operation, **params):
        # curl runs *inside* the verified Core container, even on a LAN HTTP
        # installation. Its config is piped over SSH, never part of argv.
        if operation == "LoginLocalUser":
            route = "auth/login"
        elif operation in ("CreateStack", "CreateProcedure", "UpdateStack"):
            route = "write"
        else:
            route = "read"
        data = json.dumps({"type": operation, "params": params})
        config = "data-binary = " + json.dumps(data) + "\n"
        if self.token:
            config += (
                "header = " + json.dumps("Authorization: Bearer " + self.token) + "\n"
            )
        response = capture(
            self.remote,
            f"docker exec -i {self.container} curl -q --noproxy '*' -fsS --max-time 30 "
            f"-H 'Content-Type: application/json' --config - http://127.0.0.1:9120/{route}",
            config.encode(),
        )
        result = json.loads(response)
        check(
            isinstance(result, (dict, list)) and "error" not in result,
            f"Komodo rejected {operation}",
        )
        return result


def image_command(repo, guarded):
    command = ["bash", IMAGE_SCRIPT, repo]
    if guarded:
        command.append("--quiesce")
    return command


def needs_quiesce(name, names):
    return name in QUIESCE_GUARD and "backrest" in names


def stack_config(server_id, root, name, names, image_sources=None):
    # Core stores the merged config. It cannot redact values from an
    # externally managed .env, so keep variables unresolved in this step.
    guarded = needs_quiesce(name, names)
    wrapper = "[[COMPOSE_COMMAND]] --no-interpolate --no-env-resolution"
    steps = ["config"]
    if name in (image_sources or {}):
        wrapper = (
            shlex.join(image_command(image_sources[name], guarded))
            + " [[COMPOSE_COMMAND]]"
        )
        steps.extend(["pull", "up"])
    elif name == "backrest" or guarded:
        prefix = "../backrest/" if guarded else ""
        wrapper = f"bash {prefix}scripts/komodo-up.sh [[COMPOSE_COMMAND]]"
        steps.append("up")
    return dict(
        server_id=server_id,
        project_name=name,
        files_on_host=True,
        run_directory=f"{root}/{name}",
        file_paths=compose_files(name),
        environment="",
        env_file_path=".env",
        additional_env_files=[],
        config_files=[],
        skip_secret_interp=True,
        auto_update=False,
        poll_for_updates=False,
        auto_pull=False,
        run_build=False,
        force_recreate=False,
        destroy_before_deploy=False,
        webhook_enabled=False,
        extra_args=[],
        send_alerts=not guarded or QUIESCE_GUARD[name] != "mute",
        send_unhealthy_alerts=True,
        ignore_services=[],
        compose_cmd_wrapper=wrapper,
        compose_cmd_wrapper_include=steps,
    )


def procedure_config(stack_id):
    params = dict(
        stack=stack_id,
        services=[],
        auto_pull=True,
        force_recreate=False,
        destroy_before_deploy=False,
        stop_time=None,
    )
    execution = dict(enabled=True, execution=dict(type="DeployStack", params=params))
    return dict(
        stages=[dict(name="Update", enabled=True, executions=[execution])],
        failure_alert=True,
        schedule_enabled=False,
        webhook_enabled=False,
    )


def matches(resource, desired):
    config = resource["config"]
    return not resource["template"] and all(
        config.get(k) == v for k, v in desired.items()
    )


def plan(api, root, names, before, image_sources=None):
    servers = [s for s in api.call("ListServers") if s["name"] == api.server]
    check(
        len(servers) == 1 and servers[0]["info"]["state"] == "Ok",
        "Check the selected Komodo server",
    )
    server = servers[0]["id"]
    # A name alone does not establish that Core is connected to this Docker host.
    seen = {c["id"] for c in api.call("ListContainers", server=server)}
    check(
        all(cid in seen for name in names for cid, _ in before[name].values()),
        "Check that Komodo sees this host's running containers",
    )
    stacks = api.call("ListFullStacks")
    procedures = {p["name"]: p for p in api.call("ListFullProcedures")}
    changes = []
    for name in names:
        wanted = stack_config(server, root, name, names, image_sources)
        proc = f"update-{name}"
        owners = [
            s
            for s in stacks
            if s["name"] == name
            or (
                s["config"]["server_id"] == server
                and name
                in (s["config"]["project_name"], s["info"].get("deployed_project_name"))
            )
        ]
        if not owners:
            check(proc not in procedures, f"Unexpected procedure {proc}")
            changes.append(("Stack", name, wanted))
            changes.append(("Procedure", proc, procedure_config(name)))
            continue
        stack = owners[0]
        if name in (image_sources or {}) and matches(
            stack, stack_config(server, root, name, names)
        ):
            patch = {
                key: wanted[key]
                for key in ("compose_cmd_wrapper", "compose_cmd_wrapper_include")
            }
            changes.append(
                ("Wrapper", name, {"id": stack["_id"]["$oid"], "config": patch})
            )
            wanted = stack_config(server, root, name, names)
        check(
            len(owners) == 1
            and stack["name"] == name
            and matches(stack, wanted)
            and not any(
                stack["config"][key]["command"] for key in ("pre_deploy", "post_deploy")
            )
            and stack["info"].get("deployed_project_name") in (None, name),
            f"Conflicting Komodo stack for {name}. Review it manually.",
        )
        if proc not in procedures:
            changes.append(("Procedure", proc, procedure_config(name)))
        else:
            check(
                matches(procedures[proc], procedure_config(stack["_id"]["$oid"])),
                f"Review procedure {proc}",
            )
    return changes


def overlay_check(root, names, contents):
    """Pin Compose to the private overlay, refusing stale or redirected mounts."""
    paths = [*names]
    if "backrest" in names:
        paths.append("backrest/bin")
    checksum = hashlib.sha256(contents.encode()).hexdigest()
    return f"""\
test ! -L config && test ! -L config/stacks.yaml &&
    printf '%s  %s\\n' {checksum} config/stacks.yaml | sha256sum -c --status - || {{
    echo 'Check Komodo overlay. Verify config and send settings for Komodo.' >&2
    exit 1
}}
for path in {shlex.join(f"{root}/{item}" for item in paths)}; do
    if [ ! -d "$path" ] || [ "$(realpath "$path")" != "$path" ]; then
        echo 'Missing or linked Periphery mount source.' >&2
        exit 1
    fi
done
export COMPOSE_FILE=compose.yaml:config/stacks.yaml COMPOSE_PATH_SEPARATOR=:
"""


# Docker labels bind the selected Core and every application to this host's
# exact checkout. Only collect non-secret attributes, never inspect Env.
INSPECT = """{{.Id}} {{.State.StartedAt}} {{.State.Status}} {{if index .State "Health"}}{{.State.Health.Status}}{{else}}none{{end}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{index .Config.Labels "com.docker.compose.project.working_dir"}} {{index .Config.Labels "com.docker.compose.project.config_files"}}"""


def inventory(remote, names, image_sources=None):
    projects = ["komodo", *names]
    # Docker ANDs different label filters, so list one project at a time.
    command = f"""set -eu
for project in {shlex.join(projects)}; do
    ids=$(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$project")
    test -n "$ids" || exit 1
    docker inspect --format {shlex.quote(INSPECT)} $ids
done"""
    containers = {}
    for line in capture(remote, command).decode().splitlines():
        cid, start, state, health, name, service, directory, files = line.split()
        check(
            name in projects and re.fullmatch("[0-9a-f]{64}", cid),
            "Invalid Compose project identity",
        )
        expected = [f"{remote.root}/{name}/{f}" for f in compose_files(name)]
        if name == "komodo":
            # Only Periphery is recreated. MongoDB may still list the stdin
            # override used to bootstrap Core without published ports. Check
            # the effective model for all three services below.
            with_overlay = [*expected, f"{directory}/config/stacks.yaml"]
            paths_ok = (
                files.split(",") == with_overlay
                or (service != "periphery" and files.split(",") == expected)
                or (service == "mongo" and files.split(",") == [*expected, "-"])
            )
        elif name in (image_sources or {}):
            # A newer image is the only permitted stdin override. The
            # preflight reconstructs it and compares the effective hashes.
            paths_ok = files.split(",") in (expected, [*expected, "-"])
        else:
            paths_ok = files.split(",") == expected
        check(
            directory == f"{remote.root}/{name}" and paths_ok,
            f"Unexpected deployment for {name}",
        )
        check(
            state == "running" and health in ("none", "healthy"),
            f"Check running services in {name}",
        )
        group = containers.setdefault(name, {})
        check(service not in group, f"Duplicate service in {name}")
        group[service] = (cid, start)
    check(containers.keys() == set(projects), "Missing Compose project")
    check(
        {"core", "mongo", "periphery"} == containers["komodo"].keys(),
        "Check Komodo services",
    )
    return containers


def check_management(remote, names, expected):
    overlay = overlay_check(
        remote.root, names, expected["komodo/config/stacks.yaml"]["contents"]
    )
    command = f"""set -eu
cd {shlex.quote(remote.root + "/komodo")}
{KOMODO}
{overlay}
hashes=$(docker compose config --hash '*')
test -n "$hashes"
printf '%s\\n' "$hashes" | while read -r service digest; do
    id=$(docker compose ps -q "$service")
    actual=$(docker inspect -f '{{{{index .Config.Labels "com.docker.compose.config-hash"}}}}' "$id")
    test "$digest" = "$actual" || exit 1
done"""
    capture(remote, command)


def check_files(remote, names, expected, image_sources=None):
    manifest = {}
    for name in ("komodo", *names):
        for path in [*compose_files(name), ".env"]:
            relative = f"{name}/{path}"
            if path == "compose.yaml":
                contents = Path(relative).read_bytes()
            else:
                contents = expected[relative]["contents"].encode()
            manifest[relative] = contents
    overlay = "komodo/config/stacks.yaml"
    manifest[overlay] = expected[overlay]["contents"].encode()
    if image_sources:
        source = Path(IMAGE_SCRIPT)
        check(not source.is_symlink() and source.is_file(), "Check shared image helper")
        contents = source.read_bytes()
        for name in sorted(image_sources):
            manifest[f"{name}/{IMAGE_SCRIPT}"] = contents
    if "backrest" in names:
        for path in [
            "backrest/scripts/up.sh",
            "backrest/scripts/komodo-up.sh",
            "backrest/quiesce.yaml",
        ]:
            manifest[path] = Path(path).read_bytes()
    # Read only checksums, never the deployed credentials. A different app
    # revision can be adopted after explicit review of the exact snapshot.
    files = shlex.join(manifest)
    command = f"""set -eu
cd {shlex.quote(remote.root)}
for file in {files}; do
    test -s "$file" && test -f "$file" && test "$(realpath "$file")" = "$PWD/$file" || exit 1
done
sha256sum {files}"""
    rows = capture(remote, command)
    hashes = [line.split() for line in rows.decode().splitlines()]
    check(len(hashes) == len(manifest), "Incomplete file verification")
    different = []
    for (name, data), (digest, path) in zip(manifest.items(), hashes, strict=True):
        check(
            name == path and re.fullmatch("[0-9a-f]{64}", digest),
            "Invalid checksum response",
        )
        if digest != hashlib.sha256(data).hexdigest():
            check(
                not name.startswith(("komodo/", "backrest/"))
                and not name.endswith("/" + IMAGE_SCRIPT),
                f"Reconcile {name} before import",
            )
            different.append(name)
    return different, hashlib.sha256(rows).hexdigest()


def check_revision(different, digest, apply):
    if different:
        print("Review deployed files:", ", ".join(different))
        if apply:
            check(
                os.getenv("KOMODO_REVIEWED") == digest,
                "Review the current komodo.plan before importing a different revision",
            )
        else:
            print(f"After review only: KOMODO_REVIEWED={digest}")


def verify(api, names, before):
    stacks = {s["name"]: s for s in api.call("ListFullStacks")}
    for name in names:
        info = stacks[name]["info"]
        check(
            not info.get("remote_errors")
            and not info.get("missing_files")
            and {f["path"] for f in info["remote_contents"] or []}
            == set(compose_files(name)),
            f"Review Compose files reported by Komodo for {name}",
        )
        services = api.call("ListStackServices", stack=name)
        check(
            {s["service"] for s in services} == before[name].keys()
            and all(s["state"] == "Running" for s in services),
            f"Check running services reported by Komodo for {name}",
        )
        print(f"{name}: {len(services)} running, update-{name} ready")


def preview_image(remote, agent, name, repo, guarded=False):
    command = shlex.join(
        [
            "docker",
            "exec",
            "-w",
            f"{remote.root}/{name}",
            agent,
            *image_command(repo, guarded),
            "preview",
        ]
    )
    lines = capture(remote, command).decode().splitlines()
    error = f"Invalid {name} selection preview"
    check(len(lines) == len(IMAGES[name]), error)
    temporary = []
    for service, line in zip(IMAGES[name], lines, strict=True):
        image, prefix = IMAGES[name][service]
        if name == "rtorrent":
            tag = r"[0-9]+\.[0-9]+\.[0-9]+-0\.[0-9]+\.[0-9]+"
            github = tag + r"(?: \(ignored\))?|unavailable|missing \(404\)"
        elif image == "postgres":
            tag = r"[0-9]+\.[0-9]+-alpine"
            github = tag + r"|unavailable|[0-9]+(?:\.[0-9]+)?-alpine \(ignored\)"
        else:
            tag = prefix + r"[0-9]+\.[0-9]+\.[0-9]+"
            github = tag + r"|unavailable"
            if not prefix:
                github += r"|[0-9]+\.[0-9]+ \(ignored\)"
        match = re.fullmatch(
            rf"{service}: deployed ({tag}), GitHub (?:{github}), installed ({tag}), selected ({tag})",
            line,
        )
        check(match, error)
        deployed, installed, selected = match.groups()
        if selected != deployed and installed == deployed:
            temporary.append(service)
    print("\n".join(lines))
    if temporary:
        print(
            f"Warning: {name} ({', '.join(temporary)}) would use a temporary image override. "
            "Host autostart can restore the deployed tag. Review deploy.diff before updating.",
            file=sys.stderr,
        )


def adopt(
    remote, names, expected, apply, *, image_sources=None, configure_images=False
):
    image_sources = image_sources or {}
    check(
        image_sources.keys() <= set(names) & IMAGES.keys(), "Check komodo_images.stacks"
    )
    if configure_images:
        check(image_sources and not apply, "Set komodo_images for managed stacks first")
    before = inventory(remote, names, image_sources)
    snapshot = check_files(remote, names, expected, image_sources)
    check_revision(*snapshot, apply or configure_images)
    check_management(remote, names, expected)
    agent = before["komodo"]["periphery"][0]
    check_projects(partial(capture, remote), remote.root, names, agent, image_sources)

    def preview(name):
        preview_image(
            remote, agent, name, image_sources[name], guarded=needs_quiesce(name, names)
        )

    if not apply:
        for name in image_sources:
            preview(name)
    api = Core(remote, before["komodo"]["core"][0], expected["komodo/.env"]["contents"])
    changes = plan(api, remote.root, names, before, image_sources)
    wrappers = [change for change in changes if change[0] == "Wrapper"]
    if configure_images:
        check(
            len(wrappers) == len(changes),
            "Run komodo.import for missing resources, then review komodo.plan before komodo.images",
        )
    if apply:
        check(
            not wrappers or len(wrappers) < len(changes),
            "Use komodo.images to update existing image wrappers",
        )
        # Validate all new wrappers before the first write. Existing stacks
        # need no GitHub request when retrying an import.
        for kind, name, _ in changes:
            if kind == "Stack" and name in image_sources:
                preview(name)
    if (apply or configure_images) and changes:
        check(
            snapshot == check_files(remote, names, expected, image_sources),
            "Deployed files changed during the preflight",
        )
        check(
            before == inventory(remote, names, image_sources),
            "Containers changed during the preflight",
        )
    for kind, name, config in changes:
        if kind == "Wrapper":
            if configure_images:
                print(f"Configure {name} image selection", flush=True)
                api.call("UpdateStack", **config)
            else:
                print(
                    f"Pending {name} image selection (make komodo.images)", flush=True
                )
            continue
        print(f"Create {kind}: {name}", flush=True)
        if apply:
            api.call("Create" + kind, name=name, config=config)
    if changes and not (apply or configure_images):
        return
    # Imports create missing resources only. A mixed plan must leave
    # precisely the same pending wrapper edits for explicit confirmation.
    pending = wrappers if apply else []
    if changes:
        check(
            plan(api, remote.root, names, before, image_sources) == pending,
            "Incomplete import. Inspect komodo.plan.",
        )
    verify(api, names, before)
    check(
        before == inventory(remote, names, image_sources),
        "Container identity or start time changed during verification",
    )
    if pending:
        print(
            "Import complete. Review komodo.plan, then run komodo.images for existing stacks."
        )
    else:
        print("All projects match. Container IDs and start times unchanged.")
